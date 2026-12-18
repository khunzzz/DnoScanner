from __future__ import annotations

import json
from collections.abc import Callable
from urllib.parse import urlsplit

from dnoscanner.application.evidence import EvidenceService
from dnoscanner.application.identity import IdentityFactory
from dnoscanner.application.observations import ObservationService
from dnoscanner.application.sessions import StorageStateService
from dnoscanner.application.unit_of_work import UnitOfWork
from dnoscanner.contracts.browser import BrowserCapture
from dnoscanner.contracts.events import EventEnvelope
from dnoscanner.contracts.mailbox import MailChallenge, MailFilter
from dnoscanner.contracts.registration import RegistrationRequest, RegistrationSelectors
from dnoscanner.domain.budget import Usage
from dnoscanner.domain.common import utc_now
from dnoscanner.domain.engagement import Origin
from dnoscanner.domain.evidence import EvidenceRole
from dnoscanner.domain.execution import Action, Observation
from dnoscanner.domain.identity import IdentityStatus
from dnoscanner.domain.ids import EvidenceId
from dnoscanner.ports.clock import Clock
from dnoscanner.ports.execution import ExecutionContext, ExecutorOutcome, ExecutorResult
from dnoscanner.ports.mailbox import MailboxProvider
from dnoscanner.ports.registration import RegistrationBrowser
from dnoscanner.ports.secrets import SecretVault


class RegistrationExecutor:
    def __init__(
        self,
        uow_factory: Callable[[], UnitOfWork],
        identities: IdentityFactory,
        browser: RegistrationBrowser,
        vault: SecretVault,
        mailbox: MailboxProvider,
        storage_states: StorageStateService,
        evidence: EvidenceService,
        observations: ObservationService,
        clock: Clock,
        *,
        email_domain: str = "test.local",
    ) -> None:
        self._uow_factory = uow_factory
        self._identities = identities
        self._browser = browser
        self._vault = vault
        self._mailbox = mailbox
        self._storage_states = storage_states
        self._evidence = evidence
        self._observations = observations
        self._clock = clock
        self._email_domain = email_domain

    async def execute(
        self,
        action: Action,
        attempt: int,
        context: ExecutionContext | None = None,
    ) -> ExecutorResult:
        if context is None:
            raise ValueError("Registration requires execution context")
        parameters = action.spec.parameters
        origin = Origin.parse(action.spec.target)
        role = str(parameters["role"])
        selectors = RegistrationSelectors.model_validate(parameters["selectors"])
        timeout = float(parameters["timeout_seconds"])
        max_requests = int(parameters["max_requests"])
        identity = await self._identities.allocate(
            context.workspace_id,
            action.engagement_id,
            role,
            email_domain=self._email_domain,
            actor="registration",
            correlation_id=context.correlation_id,
        )
        password = (await self._vault.material(identity.password_ref, capability="registration")).decode()

        async def challenge() -> MailChallenge:
            message = await self._mailbox.wait_message(
                MailFilter(recipient=identity.email, newer_than=identity.created_at),
                timeout,
            )
            otp = await self._mailbox.extract_otp(message.id)
            links = await self._mailbox.extract_links(message.id)
            allowed_links = tuple(link for link in links if self._allowed_link(link, context))
            return MailChallenge(otp=otp, links=allowed_links)

        result = await self._browser.register(
            RegistrationRequest(
                url=f"{origin.key}{parameters['path']}",
                role=role,
                email=identity.email,
                password=password,
                scope=context.scope,
                selectors=selectors,
                timeout_seconds=timeout,
                max_requests=max_requests,
            ),
            challenge,
        )
        if result.success:
            identity = await self._identities.mark_status(
                context.workspace_id,
                identity,
                IdentityStatus.REGISTERED,
                actor="registration",
                correlation_id=context.correlation_id,
            )
            await self._storage_states.import_bytes(
                context.workspace_id,
                action.engagement_id,
                origin,
                role,
                json.dumps(result.storage_state).encode(),
                actor="registration",
                correlation_id=context.correlation_id,
            )
        evidence_ids = await self._capture(context, action, result.capture)
        observation = Observation.create(
            action.engagement_id,
            action.id,
            "registration.playwright",
            f"Registration for role {role} completed with success={result.success}",
            evidence_ids,
            observed_at=self._clock.now(),
        )
        async with self._uow_factory() as uow:
            await self._observations.record_in_transaction(
                uow,
                context.workspace_id,
                observation,
                actor="registration",
                correlation_id=context.correlation_id,
            )
            await uow.events.append(
                context.workspace_id,
                EventEnvelope.create(
                    event_type="registration.completed",
                    schema_version=1,
                    occurred_at=observation.observed_at,
                    workspace_id=context.workspace_id,
                    engagement_id=action.engagement_id,
                    aggregate_type="observation",
                    aggregate_id=observation.id,
                    aggregate_version=1,
                    actor="registration",
                    correlation_id=context.correlation_id,
                    payload={
                        "identity_id": str(identity.id),
                        "role": role,
                        "success": result.success,
                        "cleanup_required": identity.cleanup_required,
                    },
                ),
            )
            await uow.commit()
        return ExecutorResult(
            outcome=ExecutorOutcome.SUCCEEDED if result.success else ExecutorOutcome.FAILED,
            actual=Usage(actions=1, side_effects=1, requests=result.capture.request_count),
            receipt=f"registration:{identity.id}",
            observation_id=observation.id,
            reason=None if result.success else "Registration browser did not reach success state",
        )

    async def _capture(
        self, context: ExecutionContext, action: Action, capture: BrowserCapture
    ) -> tuple[EvidenceId, ...]:
        ids = []
        for _kind, payload, media_type in (
            ("screenshot", capture.screenshot, "image/png"),
            ("dom", capture.dom, "text/html"),
            (
                "console",
                json.dumps(
                    {
                        "console": [item.model_dump(mode="json") for item in capture.console],
                        "page_errors": list(capture.page_errors),
                    }
                ).encode(),
                "application/json",
            ),
        ):
            evidence = await self._evidence.capture(
                context.workspace_id,
                action.engagement_id,
                payload,
                media_type,
                "registration",
                EvidenceRole.CONTEXT,
                "registration.playwright",
                source_action_id=action.id,
                asset_ids=(),
                scope_version=context.scope.version,
                target_build=capture.target_build,
                session_version="registered",
                acl=("sensitive",),
                actor="registration",
                correlation_id=context.correlation_id,
            )
            ids.append(evidence.id)
        return tuple(ids)

    @staticmethod
    def _allowed_link(link: str, context: ExecutionContext) -> bool:
        parsed = urlsplit(link)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            return False
        origin = Origin(
            parsed.scheme,
            parsed.hostname.lower(),
            parsed.port or (443 if parsed.scheme == "https" else 80),
        )
        return context.scope.allows_origin(origin, utc_now())
