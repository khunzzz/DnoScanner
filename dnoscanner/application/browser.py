from __future__ import annotations

from collections.abc import Callable
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from dnoscanner.application.errors import AggregateNotFound
from dnoscanner.application.replay import ReplaySubmission
from dnoscanner.application.unit_of_work import UnitOfWork
from dnoscanner.contracts.events import EventEnvelope
from dnoscanner.contracts.workflows import IntentWorkflowInput
from dnoscanner.domain.budget import Usage
from dnoscanner.domain.common import deterministic_id
from dnoscanner.domain.engagement import EngagementState, Origin
from dnoscanner.domain.evidence import EvidenceRole
from dnoscanner.domain.execution import Action, ActionSpec, Intent
from dnoscanner.domain.ids import AssetId, BudgetId, EngagementId, WorkspaceId
from dnoscanner.ports.clock import Clock


class BrowserService:
    def __init__(self, uow_factory: Callable[[], UnitOfWork], clock: Clock) -> None:
        self._uow_factory = uow_factory
        self._clock = clock

    async def capture(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        budget_id: BudgetId,
        url: str,
        *,
        role: str,
        full_page: bool = True,
        trace: bool = False,
        timeout_seconds: float = 30,
        max_requests: int = 50,
        evidence_role: EvidenceRole = EvidenceRole.CONTEXT,
        idempotency_key: str | None = None,
        requires_approval: bool = False,
        actor: str = "operator",
        correlation_id: UUID | None = None,
    ) -> ReplaySubmission:
        origin, path = self._target(url)
        if not 1 <= timeout_seconds <= 120 or not 1 <= max_requests <= 1000:
            raise ValueError("Invalid browser timeout or request limit")
        if not role.strip():
            raise ValueError("Browser role must not be empty")
        parameters = {
            "path": path,
            "role": role,
            "full_page": full_page,
            "trace": trace,
            "timeout_seconds": timeout_seconds,
            "max_requests": max_requests,
            "evidence_role": evidence_role.value,
        }
        spec = ActionSpec.create("browser.capture", origin.key, parameters)
        key = idempotency_key or uuid4().hex
        correlation_id = correlation_id or uuid4()
        async with self._uow_factory() as uow:
            existing = await uow.executions.get_by_idempotency(workspace_id, engagement_id, key)
            if existing is not None:
                action = await uow.actions.get(workspace_id, existing.action_id)
                if action is None:
                    raise AggregateNotFound("action", existing.action_id)
                if action.spec != spec:
                    raise ValueError("Idempotency key is already bound to another browser capture")
                budget = await uow.budgets.get(workspace_id, budget_id)
                if budget is None:
                    raise AggregateNotFound("budget", budget_id)
                return ReplaySubmission(
                    workflow_id=f"intent-{action.id}",
                    input=self._input(
                        workspace_id, engagement_id, action, budget_id, budget.version, requires_approval, actor
                    ),
                    duplicate=True,
                )
            engagement = await uow.engagements.get(workspace_id, engagement_id)
            if engagement is None:
                raise AggregateNotFound("engagement", engagement_id)
            if engagement.state != EngagementState.RUNNING:
                raise ValueError("Engagement must be running")
            if not engagement.scope.allows_origin(origin, self._clock.now()):
                raise ValueError("Browser target is outside scope")
            budget = await uow.budgets.get(workspace_id, budget_id)
            if budget is None:
                raise AggregateNotFound("budget", budget_id)
            asset_id = AssetId(deterministic_id("dnoscanner.asset.v1", (str(engagement_id), origin.key)))
            now = self._clock.now()
            intent = Intent.propose(engagement_id, spec, (asset_id,), created_at=now).accept(now)
            await uow.intents.add(workspace_id, intent)
            action = Action.create(engagement_id, intent.id, spec, idempotency_key=key, created_at=now)
            await uow.events.append(
                workspace_id,
                EventEnvelope.create(
                    event_type="intent.accepted",
                    schema_version=1,
                    occurred_at=now,
                    workspace_id=workspace_id,
                    engagement_id=engagement_id,
                    aggregate_type="intent",
                    aggregate_id=intent.id,
                    aggregate_version=intent.version,
                    actor=actor,
                    correlation_id=correlation_id,
                    payload={
                        "action_hash": spec.fingerprint.value,
                        "action_kind": spec.kind,
                        "target": spec.target,
                        "capture": "browser",
                    },
                ),
            )
            await uow.commit()
        return ReplaySubmission(
            workflow_id=f"intent-{action.id}",
            input=self._input(workspace_id, engagement_id, action, budget_id, budget.version, requires_approval, actor),
        )

    @staticmethod
    def _input(
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        action: Action,
        budget_id: BudgetId,
        budget_version: int,
        requires_approval: bool,
        actor: str,
    ) -> IntentWorkflowInput:
        parameters = action.spec.parameters
        max_requests = parameters["max_requests"]
        if not isinstance(max_requests, int):
            raise ValueError("Browser max_requests must be an integer")
        return IntentWorkflowInput(
            workspace_id=workspace_id,
            engagement_id=engagement_id,
            action=action,
            budget_id=budget_id,
            budget_version=budget_version,
            estimate=Usage(actions=1, requests=max_requests),
            origin=Origin.parse(action.spec.target),
            requires_approval=requires_approval,
            actor=actor,
        )

    @staticmethod
    def _target(url: str) -> tuple[Origin, str]:
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or parsed.hostname is None:
            raise ValueError("Browser target must use HTTP(S)")
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("Browser target cannot contain credentials, query, or fragment")
        origin = Origin(
            parsed.scheme,
            parsed.hostname.rstrip(".").encode("idna").decode("ascii").lower(),
            parsed.port or (443 if parsed.scheme == "https" else 80),
        )
        return origin, parsed.path or "/"
