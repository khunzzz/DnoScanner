from __future__ import annotations

from collections.abc import Callable
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from dnoscanner.application.errors import AggregateNotFound
from dnoscanner.application.unit_of_work import UnitOfWork
from dnoscanner.contracts.events import EventEnvelope
from dnoscanner.contracts.registration import RegistrationSelectors
from dnoscanner.contracts.submissions import ActionSubmission
from dnoscanner.contracts.workflows import IntentWorkflowInput
from dnoscanner.domain.budget import Usage
from dnoscanner.domain.engagement import EngagementState, Origin
from dnoscanner.domain.execution import Action, ActionSpec, Intent
from dnoscanner.domain.ids import BudgetId, EngagementId, WorkspaceId
from dnoscanner.ports.clock import Clock


class RegistrationService:
    def __init__(self, uow_factory: Callable[[], UnitOfWork], clock: Clock) -> None:
        self._uow_factory = uow_factory
        self._clock = clock

    async def create(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        budget_id: BudgetId,
        url: str,
        *,
        role: str,
        selectors: RegistrationSelectors | None = None,
        timeout_seconds: float = 300,
        max_requests: int = 50,
        idempotency_key: str | None = None,
        actor: str = "operator",
        correlation_id: UUID | None = None,
    ) -> ActionSubmission:
        origin, path = self._target(url)
        selectors = selectors or RegistrationSelectors()
        spec = ActionSpec.create(
            "registration.run",
            origin.key,
            {
                "path": path,
                "role": role,
                "selectors": selectors.model_dump(mode="json"),
                "timeout_seconds": timeout_seconds,
                "max_requests": max_requests,
            },
            side_effecting=True,
        )
        key = idempotency_key or uuid4().hex
        correlation_id = correlation_id or uuid4()
        async with self._uow_factory() as uow:
            engagement = await uow.engagements.get(workspace_id, engagement_id)
            if engagement is None:
                raise AggregateNotFound("engagement", engagement_id)
            if engagement.state != EngagementState.RUNNING:
                raise ValueError("Engagement must be running")
            if not engagement.scope.allows_origin(origin, self._clock.now()):
                raise ValueError("Registration target is outside scope")
            budget = await uow.budgets.get(workspace_id, budget_id)
            if budget is None:
                raise AggregateNotFound("budget", budget_id)
            existing = await uow.executions.get_by_idempotency(workspace_id, engagement_id, key)
            if existing is not None:
                action = await uow.actions.get(workspace_id, existing.action_id)
                if action is None:
                    raise AggregateNotFound("action", existing.action_id)
                if action.spec != spec:
                    raise ValueError("Idempotency key is bound to another registration")
                return ActionSubmission(
                    workflow_id=f"intent-{action.id}",
                    input=self._input(workspace_id, engagement_id, action, budget_id, budget.version, actor),
                    duplicate=True,
                )
            now = self._clock.now()
            intent = Intent.propose(engagement_id, spec, (), created_at=now).accept(now)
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
                        "registration": True,
                    },
                ),
            )
            await uow.commit()
        return ActionSubmission(
            workflow_id=f"intent-{action.id}",
            input=self._input(workspace_id, engagement_id, action, budget_id, budget.version, actor),
        )

    @staticmethod
    def _input(
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        action: Action,
        budget_id: BudgetId,
        budget_version: int,
        actor: str,
    ) -> IntentWorkflowInput:
        return IntentWorkflowInput(
            workspace_id=workspace_id,
            engagement_id=engagement_id,
            action=action,
            budget_id=budget_id,
            budget_version=budget_version,
            estimate=Usage(actions=1, side_effects=1),
            origin=Origin.parse(action.spec.target),
            requires_approval=True,
            actor=actor,
        )

    @staticmethod
    def _target(url: str) -> tuple[Origin, str]:
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("Registration target must use HTTP(S)")
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("Registration URL cannot contain credentials, query, or fragment")
        origin = Origin(
            parsed.scheme,
            parsed.hostname.lower(),
            parsed.port or (443 if parsed.scheme == "https" else 80),
        )
        return origin, parsed.path or "/"
