from __future__ import annotations

from collections.abc import Callable
from uuid import UUID, uuid4

from dnoscanner.application.errors import AggregateNotFound
from dnoscanner.application.unit_of_work import UnitOfWork
from dnoscanner.contracts.events import EventEnvelope
from dnoscanner.contracts.protocols import ProtocolKind
from dnoscanner.contracts.submissions import ActionSubmission
from dnoscanner.contracts.traffic import ReplayMode, RequestTemplate
from dnoscanner.contracts.workflows import IntentWorkflowInput
from dnoscanner.domain.budget import Usage
from dnoscanner.domain.common import deterministic_id
from dnoscanner.domain.engagement import EngagementState, Origin
from dnoscanner.domain.execution import Action, ActionSpec, Intent
from dnoscanner.domain.ids import (
    ActionId,
    BudgetId,
    EngagementId,
    RequestTemplateId,
    WorkspaceId,
)
from dnoscanner.ports.clock import Clock

ReplaySubmission = ActionSubmission


class ReplayService:
    def __init__(self, uow_factory: Callable[[], UnitOfWork], clock: Clock) -> None:
        self._uow_factory = uow_factory
        self._clock = clock

    async def create(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        template_id: RequestTemplateId,
        budget_id: BudgetId,
        *,
        role: str,
        replay_mode: ReplayMode,
        idempotency_key: str | None = None,
        noise_profile: str = "normal",
        protocol: ProtocolKind = ProtocolKind.HTTP1,
        requires_approval: bool = False,
        actor: str = "operator",
        correlation_id: UUID | None = None,
    ) -> ReplaySubmission:
        correlation_id = correlation_id or uuid4()
        key = idempotency_key or uuid4().hex
        parameters: dict[str, str] = {
            "template_id": str(template_id),
            "role": role,
            "replay_mode": replay_mode.value,
            "noise_profile": noise_profile,
        }
        if protocol != ProtocolKind.HTTP1:
            parameters["protocol"] = protocol.value
        kind = self._kind(protocol)
        action_id = ActionId(deterministic_id("dnoscanner.replay.action.v1", (str(engagement_id), key)))
        async with self._uow_factory() as uow:
            existing = await uow.executions.get_by_idempotency(workspace_id, engagement_id, key)
            if existing is not None:
                action = await uow.actions.get(workspace_id, existing.action_id)
                if action is None:
                    raise AggregateNotFound("action", existing.action_id)
                if action.spec.parameters != parameters or action.spec.kind != kind:
                    raise ValueError("Idempotency key is already bound to another replay")
                return ReplaySubmission(
                    workflow_id=f"intent-{action.id}",
                    input=self._workflow_input(
                        workspace_id,
                        engagement_id,
                        action,
                        budget_id,
                        await self._budget_version(uow, workspace_id, budget_id),
                        requires_approval=requires_approval,
                        actor=actor,
                    ),
                    duplicate=True,
                )
            existing_action = await uow.actions.get(workspace_id, action_id)
            if existing_action is not None:
                if (
                    existing_action.idempotency_key != key
                    or existing_action.spec.parameters != parameters
                    or existing_action.spec.kind != kind
                ):
                    raise ValueError("Idempotency key is already bound to another replay")
                return ReplaySubmission(
                    workflow_id=f"intent-{existing_action.id}",
                    input=self._workflow_input(
                        workspace_id,
                        engagement_id,
                        existing_action,
                        budget_id,
                        await self._budget_version(uow, workspace_id, budget_id),
                        requires_approval=requires_approval,
                        actor=actor,
                    ),
                    duplicate=True,
                )
            engagement = await uow.engagements.get(workspace_id, engagement_id)
            if engagement is None:
                raise AggregateNotFound("engagement", engagement_id)
            if engagement.state != EngagementState.RUNNING:
                raise ValueError("Engagement must be running")
            template = await uow.request_templates.get(workspace_id, template_id)
            if template is None:
                raise AggregateNotFound("request_template", template_id)
            if template.engagement_id != engagement_id:
                raise ValueError("Request template belongs to another engagement")
            budget_version = await self._budget_version(uow, workspace_id, budget_id)
            spec = ActionSpec.create(
                kind,
                template.origin.key,
                parameters,
                side_effecting=template.side_effecting or bool(template.body and protocol == ProtocolKind.WEBSOCKET),
            )
            now = self._clock.now()
            intent = Intent.propose(engagement_id, spec, (), created_at=now).accept(now)
            await uow.intents.add(workspace_id, intent)
            action = Action(action_id, engagement_id, intent.id, spec, key, now)
            await uow.actions.add(workspace_id, action)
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
                        "replay_mode": replay_mode.value,
                    },
                ),
            )
            await uow.commit()
        return ReplaySubmission(
            workflow_id=f"intent-{action.id}",
            input=self._workflow_input(
                workspace_id,
                engagement_id,
                action,
                budget_id,
                budget_version,
                requires_approval=requires_approval or noise_profile == "aggressive",
                actor=actor,
            ),
        )

    async def templates(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
    ) -> tuple[RequestTemplate, ...]:
        async with self._uow_factory() as uow:
            templates = await uow.request_templates.list(workspace_id, engagement_id)
            await uow.commit()
        return templates

    @staticmethod
    def _kind(protocol: ProtocolKind) -> str:
        match protocol:
            case ProtocolKind.HTTP1:
                return "http.request"
            case ProtocolKind.HTTP2:
                return "protocol.http2"
            case ProtocolKind.WEBSOCKET:
                return "protocol.websocket"
            case ProtocolKind.SSE:
                return "protocol.sse"

    @staticmethod
    async def _budget_version(uow: UnitOfWork, workspace_id: WorkspaceId, budget_id: BudgetId) -> int:
        budget = await uow.budgets.get(workspace_id, budget_id)
        if budget is None:
            raise AggregateNotFound("budget", budget_id)
        return budget.version

    @staticmethod
    def _workflow_input(
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        action: Action,
        budget_id: BudgetId,
        budget_version: int,
        *,
        requires_approval: bool,
        actor: str,
    ) -> IntentWorkflowInput:
        side_effecting = action.spec.side_effecting
        return IntentWorkflowInput(
            workspace_id=workspace_id,
            engagement_id=engagement_id,
            action=action,
            budget_id=budget_id,
            budget_version=budget_version,
            estimate=Usage(actions=1, side_effects=int(side_effecting), requests=1 if side_effecting else 2),
            origin=Origin.parse(action.spec.target),
            requires_approval=requires_approval,
            actor=actor,
        )
