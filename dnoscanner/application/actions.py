from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from uuid import UUID

from pydantic.dataclasses import dataclass

from dnoscanner.application.errors import AggregateNotFound, ApplicationError
from dnoscanner.application.unit_of_work import UnitOfWork
from dnoscanner.contracts.events import EventEnvelope
from dnoscanner.domain.budget import BudgetAccount, Usage
from dnoscanner.domain.engagement import Engagement, EngagementState, Origin, TcpTarget
from dnoscanner.domain.errors import InvalidTransition, InvariantViolation
from dnoscanner.domain.execution import Action
from dnoscanner.domain.ids import (
    ApprovalId,
    BudgetId,
    EngagementId,
    ExecutionId,
    IntentId,
    ObservationId,
    WorkspaceId,
)
from dnoscanner.domain.ledger import ExecutionRecord, ExecutionState
from dnoscanner.domain.policy import (
    ApprovalRequest,
    ApprovalScope,
    ApprovalState,
    DecisionKind,
    PolicyDecision,
    PolicyEngine,
)
from dnoscanner.ports.clock import Clock
from dnoscanner.ports.execution import ExecutionContext


class PolicyDenied(ApplicationError):
    def __init__(self, decision: PolicyDecision) -> None:
        super().__init__(decision.reason)
        self.decision = decision


class BudgetExceeded(ApplicationError):
    pass


@dataclass(frozen=True, slots=True)
class PreparedAction:
    execution: ExecutionRecord
    decision: PolicyDecision
    approval: ApprovalRequest | None


@dataclass(frozen=True, slots=True)
class DispatchDecision:
    execution: ExecutionRecord
    decision: PolicyDecision


class ActionService:
    def __init__(self, uow_factory: Callable[[], UnitOfWork], clock: Clock) -> None:
        self._uow_factory = uow_factory
        self._clock = clock
        self._policy = PolicyEngine()

    async def execution_context(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        *,
        correlation_id: UUID,
    ) -> ExecutionContext:
        async with self._uow_factory() as uow:
            engagement = await self._engagement(uow, workspace_id, engagement_id, require_running=True)
            await uow.commit()
        return ExecutionContext(workspace_id=workspace_id, correlation_id=correlation_id, scope=engagement.scope)

    async def create_budget(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        limits: Usage,
        *,
        actor: str,
        correlation_id: UUID,
    ) -> BudgetAccount:
        account = BudgetAccount.create(engagement_id, limits, created_at=self._clock.now())
        async with self._uow_factory() as uow:
            if await uow.engagements.get(workspace_id, engagement_id) is None:
                raise AggregateNotFound("engagement", engagement_id)
            await uow.budgets.add(workspace_id, account)
            await uow.events.append(
                workspace_id,
                EventEnvelope.create(
                    event_type="budget.created",
                    schema_version=1,
                    occurred_at=account.created_at,
                    workspace_id=workspace_id,
                    engagement_id=engagement_id,
                    aggregate_type="budget",
                    aggregate_id=account.id,
                    aggregate_version=account.version,
                    actor=actor,
                    correlation_id=correlation_id,
                ),
            )
            await uow.commit()
        return account

    async def prepare(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        action: Action,
        *,
        approval_expires_at: datetime | None = None,
        origin: Origin | None = None,
        tcp_target: TcpTarget | None = None,
        requires_approval: bool = False,
        actor: str,
        correlation_id: UUID,
    ) -> PreparedAction:
        now = self._clock.now()
        async with self._uow_factory() as uow:
            engagement = await self._engagement(uow, workspace_id, engagement_id, require_running=True)
            decision = self._policy.evaluate(
                action.spec,
                engagement.scope,
                now,
                origin=origin,
                tcp_target=tcp_target,
                requires_approval=requires_approval,
            )
            if decision.kind == DecisionKind.DENY:
                raise PolicyDenied(decision)
            existing = await uow.executions.get_by_idempotency(
                workspace_id,
                engagement_id,
                action.idempotency_key,
            )
            if existing is not None:
                if existing.action_hash != action.spec.fingerprint:
                    raise InvalidTransition("Idempotency key is already bound to another action")
                existing_approval = await self._execution_approval(uow, workspace_id, existing)
                return PreparedAction(existing, decision, existing_approval)

            execution = ExecutionRecord.intend(action, created_at=now)
            approval: ApprovalRequest | None = None
            if decision.kind == DecisionKind.ASK:
                if approval_expires_at is None:
                    raise InvariantViolation("Ask decision requires an approval deadline")
                deadline = approval_expires_at
                if engagement.scope.expires_at is not None:
                    deadline = min(deadline, engagement.scope.expires_at)
                approval = ApprovalRequest.create(
                    engagement_id,
                    decision,
                    deadline,
                    approval_scope=ApprovalScope.ONCE,
                    created_at=now,
                )
                execution = execution.attach_approval(approval.id, now)
            else:
                execution = execution.approve(now)

            existing_action = await uow.actions.get(workspace_id, action.id)
            if existing_action is None:
                await uow.actions.add(workspace_id, action)
            elif existing_action != action:
                raise InvalidTransition("Action ID is already bound to another payload")
            await uow.executions.add(workspace_id, execution)
            if approval is not None:
                await uow.approvals.add(workspace_id, approval)
            await uow.events.append(
                workspace_id,
                await self._event(
                    uow,
                    workspace_id,
                    execution,
                    "action.approval_requested" if approval is not None else "action.approved",
                    actor,
                    correlation_id,
                    now,
                    details={"action_kind": action.spec.kind, "target": action.spec.target},
                ),
            )
            await uow.commit()
        return PreparedAction(execution, decision, approval)

    async def approve(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        execution_id: ExecutionId,
        approval_id: ApprovalId,
        expected_execution_version: int,
        expected_approval_version: int,
        *,
        actor: str,
        correlation_id: UUID,
    ) -> PreparedAction:
        now = self._clock.now()
        async with self._uow_factory() as uow:
            execution = await self._execution(uow, workspace_id, execution_id)
            approval = await self._approval(uow, workspace_id, approval_id)
            if execution.approval_id != approval.id or approval.engagement_id != engagement_id:
                raise InvalidTransition("Approval is not linked to this execution")
            if approval.state == ApprovalState.APPROVED and execution.state == ExecutionState.APPROVED:
                decision = PolicyDecision(
                    DecisionKind.ASK, execution.action_hash, approval.scope_version, "Approved", now
                )
                return PreparedAction(execution, decision, approval)
            approval = approval.approve(actor, now)
            execution = execution.approve(now)
            await uow.approvals.save(workspace_id, approval, expected_approval_version)
            await uow.executions.save(workspace_id, execution, expected_execution_version)
            await uow.events.append(
                workspace_id,
                await self._event(uow, workspace_id, execution, "action.operator_approved", actor, correlation_id, now),
            )
            await uow.commit()
        decision = PolicyDecision(DecisionKind.ASK, execution.action_hash, approval.scope_version, "Approved", now)
        return PreparedAction(execution, decision, approval)

    async def deny(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        execution_id: ExecutionId,
        approval_id: ApprovalId,
        expected_execution_version: int,
        expected_approval_version: int,
        *,
        actor: str,
        correlation_id: UUID,
    ) -> ExecutionRecord:
        now = self._clock.now()
        async with self._uow_factory() as uow:
            execution = await self._execution(uow, workspace_id, execution_id)
            approval = await self._approval(uow, workspace_id, approval_id)
            if execution.approval_id != approval.id or approval.engagement_id != engagement_id:
                raise InvalidTransition("Approval is not linked to this execution")
            if approval.state == ApprovalState.DENIED and execution.state == ExecutionState.FAILED:
                return execution
            approval = approval.deny(actor, now)
            execution = execution.reject("Operator denied the action", now)
            await uow.approvals.save(workspace_id, approval, expected_approval_version)
            await uow.executions.save(workspace_id, execution, expected_execution_version)
            await uow.events.append(
                workspace_id,
                await self._event(uow, workspace_id, execution, "action.operator_denied", actor, correlation_id, now),
            )
            await uow.commit()
        return execution

    async def expire(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        execution_id: ExecutionId,
        approval_id: ApprovalId,
        expected_execution_version: int,
        expected_approval_version: int,
        *,
        actor: str,
        correlation_id: UUID,
    ) -> ExecutionRecord:
        now = self._clock.now()
        async with self._uow_factory() as uow:
            execution = await self._execution(uow, workspace_id, execution_id)
            approval = await self._approval(uow, workspace_id, approval_id)
            if execution.approval_id != approval.id or approval.engagement_id != engagement_id:
                raise InvalidTransition("Approval is not linked to this execution")
            if approval.state == ApprovalState.EXPIRED and execution.state == ExecutionState.FAILED:
                return execution
            approval = approval.expire(now)
            execution = execution.reject("Approval expired", now)
            await uow.approvals.save(workspace_id, approval, expected_approval_version)
            await uow.executions.save(workspace_id, execution, expected_execution_version)
            await uow.events.append(
                workspace_id,
                await self._event(uow, workspace_id, execution, "action.approval_expired", actor, correlation_id, now),
            )
            await uow.commit()
        return execution

    async def cancel(
        self,
        workspace_id: WorkspaceId,
        execution_id: ExecutionId,
        expected_execution_version: int,
        *,
        expected_approval_version: int | None = None,
        reason: str,
        actor: str,
        correlation_id: UUID,
    ) -> ExecutionRecord:
        now = self._clock.now()
        async with self._uow_factory() as uow:
            execution = await self._execution(uow, workspace_id, execution_id)
            if execution.state == ExecutionState.CANCELLED:
                return execution
            approval = await self._execution_approval(uow, workspace_id, execution)
            if approval is not None and approval.state in {ApprovalState.PENDING, ApprovalState.APPROVED}:
                if expected_approval_version is None:
                    raise InvariantViolation("Approval version is required for cancellation")
                approval = approval.revoke(actor, now)
                await uow.approvals.save(workspace_id, approval, expected_approval_version)
            execution = execution.cancel(reason, now)
            await uow.executions.save(workspace_id, execution, expected_execution_version)
            await uow.events.append(
                workspace_id,
                await self._event(uow, workspace_id, execution, "action.cancelled", actor, correlation_id, now),
            )
            await uow.commit()
        return execution

    async def mark_dispatched(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        execution_id: ExecutionId,
        expected_execution_version: int,
        budget_id: BudgetId,
        expected_budget_version: int,
        estimate: Usage,
        executor_id: str,
        *,
        origin: Origin | None = None,
        tcp_target: TcpTarget | None = None,
        actor: str,
        correlation_id: UUID,
    ) -> DispatchDecision:
        now = self._clock.now()
        async with self._uow_factory() as uow:
            engagement = await self._engagement(uow, workspace_id, engagement_id, require_running=True)
            execution = await self._execution(uow, workspace_id, execution_id)
            action = await uow.actions.get(workspace_id, execution.action_id)
            if action is None:
                raise AggregateNotFound("action", execution.action_id)
            decision = self._policy.evaluate(
                action.spec,
                engagement.scope,
                now,
                origin=origin,
                tcp_target=tcp_target,
            )
            if decision.kind == DecisionKind.DENY:
                raise PolicyDenied(decision)
            if execution.state == ExecutionState.DISPATCHED and execution.attempts[-1].executor_id == executor_id:
                return DispatchDecision(execution, decision)

            approval: ApprovalRequest | None = None
            if decision.kind == DecisionKind.ASK:
                approval = await self._execution_approval(uow, workspace_id, execution)
                if approval is None:
                    raise InvalidTransition("Action requires an approval")
                approval.assert_usable(execution.action_hash, engagement.scope.version, now)

            budget = await uow.budgets.get(workspace_id, budget_id)
            if budget is None:
                raise AggregateNotFound("budget", budget_id)
            try:
                budget = budget.reserve(execution.action_id, estimate, now)
            except InvariantViolation as exc:
                raise BudgetExceeded(str(exc)) from exc
            execution = execution.mark_dispatched(executor_id, now)
            if approval is not None and approval.approval_scope == ApprovalScope.ONCE:
                consumed = approval.consume(execution.action_hash, engagement.scope.version, now)
                await uow.approvals.save(workspace_id, consumed, approval.version)

            await uow.budgets.save(workspace_id, budget, expected_budget_version)
            await uow.executions.save(workspace_id, execution, expected_execution_version)
            await uow.events.append(
                workspace_id,
                await self._event(uow, workspace_id, execution, "action.dispatched", actor, correlation_id, now),
            )
            await uow.commit()
        return DispatchDecision(execution, decision)

    async def mark_unknown(
        self,
        workspace_id: WorkspaceId,
        execution_id: ExecutionId,
        expected_version: int,
        reason: str,
        *,
        actor: str,
        correlation_id: UUID,
    ) -> ExecutionRecord:
        return await self._close_execution(
            workspace_id,
            execution_id,
            expected_version,
            actor,
            correlation_id,
            event_type="action.unknown_outcome",
            operation=lambda execution, now: execution.mark_unknown(reason, now),
        )

    async def record_success(
        self,
        workspace_id: WorkspaceId,
        execution_id: ExecutionId,
        expected_execution_version: int,
        budget_id: BudgetId,
        expected_budget_version: int,
        actual: Usage,
        receipt: str,
        observation_id: ObservationId,
        *,
        actor: str,
        correlation_id: UUID,
    ) -> ExecutionRecord:
        now = self._clock.now()
        async with self._uow_factory() as uow:
            execution = await self._execution(uow, workspace_id, execution_id)
            if execution.state == ExecutionState.SUCCEEDED:
                if execution.executor_receipt == receipt and execution.observation_id == observation_id:
                    return execution
                raise InvalidTransition("Execution already succeeded with a different result")
            budget = await uow.budgets.get(workspace_id, budget_id)
            if budget is None:
                raise AggregateNotFound("budget", budget_id)
            budget = budget.settle(execution.action_id, actual, now)
            execution = execution.succeed(receipt, observation_id, now)
            await uow.budgets.save(workspace_id, budget, expected_budget_version)
            await uow.executions.save(workspace_id, execution, expected_execution_version)
            await uow.events.append(
                workspace_id,
                await self._event(
                    uow,
                    workspace_id,
                    execution,
                    "action.succeeded",
                    actor,
                    correlation_id,
                    now,
                    details={"observation_id": str(observation_id), "requests": actual.requests},
                ),
            )
            await uow.commit()
        return execution

    async def record_failure(
        self,
        workspace_id: WorkspaceId,
        execution_id: ExecutionId,
        expected_execution_version: int,
        budget_id: BudgetId,
        expected_budget_version: int,
        reason: str,
        *,
        actor: str,
        correlation_id: UUID,
    ) -> ExecutionRecord:
        now = self._clock.now()
        async with self._uow_factory() as uow:
            execution = await self._execution(uow, workspace_id, execution_id)
            if execution.state == ExecutionState.FAILED:
                return execution
            budget = await uow.budgets.get(workspace_id, budget_id)
            if budget is None:
                raise AggregateNotFound("budget", budget_id)
            budget = budget.release(execution.action_id, now)
            execution = execution.fail(reason, now)
            await uow.budgets.save(workspace_id, budget, expected_budget_version)
            await uow.executions.save(workspace_id, execution, expected_execution_version)
            await uow.events.append(
                workspace_id,
                await self._event(uow, workspace_id, execution, "action.failed", actor, correlation_id, now),
            )
            await uow.commit()
        return execution

    async def _close_execution(
        self,
        workspace_id: WorkspaceId,
        execution_id: ExecutionId,
        expected_version: int,
        actor: str,
        correlation_id: UUID,
        *,
        event_type: str,
        operation: Callable[[ExecutionRecord, datetime], ExecutionRecord],
    ) -> ExecutionRecord:
        now = self._clock.now()
        async with self._uow_factory() as uow:
            execution = await self._execution(uow, workspace_id, execution_id)
            if execution.state == ExecutionState.UNKNOWN_OUTCOME and event_type == "action.unknown_outcome":
                return execution
            execution = operation(execution, now)
            await uow.executions.save(workspace_id, execution, expected_version)
            await uow.events.append(
                workspace_id,
                await self._event(uow, workspace_id, execution, event_type, actor, correlation_id, now),
            )
            await uow.commit()
        return execution

    async def complete_intent(
        self,
        workspace_id: WorkspaceId,
        intent_id: IntentId,
        state: ExecutionState,
        *,
        actor: str,
        correlation_id: UUID,
    ) -> bool:
        now = self._clock.now()
        async with self._uow_factory() as uow:
            intent = await uow.intents.get(workspace_id, intent_id)
            if intent is None:
                await uow.commit()
                return False
            if intent.terminal:
                await uow.commit()
                return True
            updated = intent.lease("workflow", now + timedelta(hours=1), now).dispatch("workflow", now)
            if state == ExecutionState.SUCCEEDED:
                updated = updated.complete("workflow", now)
            elif state == ExecutionState.CANCELLED:
                updated = updated.cancel("Workflow cancelled", now)
            else:
                updated = updated.fail("workflow", state.value, now)
            await uow.intents.save(workspace_id, updated, intent.version)
            await uow.events.append(
                workspace_id,
                EventEnvelope.create(
                    event_type="intent.completed",
                    schema_version=1,
                    occurred_at=now,
                    workspace_id=workspace_id,
                    engagement_id=intent.engagement_id,
                    aggregate_type="intent",
                    aggregate_id=intent.id,
                    aggregate_version=updated.version,
                    actor=actor,
                    correlation_id=correlation_id,
                    payload={
                        "state": updated.state.value,
                        "reason": updated.close_reason,
                        "action_kind": intent.action.kind,
                        "target": intent.action.target,
                    },
                ),
            )
            await uow.commit()
        return True

    async def _engagement(
        self,
        uow: UnitOfWork,
        workspace_id: UUID,
        engagement_id: UUID,
        *,
        require_running: bool,
    ) -> Engagement:
        engagement = await uow.engagements.get(workspace_id, engagement_id)
        if engagement is None:
            raise AggregateNotFound("engagement", engagement_id)
        if require_running and engagement.state != EngagementState.RUNNING:
            raise InvalidTransition("Engagement must be running")
        return engagement

    async def _execution(
        self,
        uow: UnitOfWork,
        workspace_id: UUID,
        execution_id: ExecutionId,
    ) -> ExecutionRecord:
        execution = await uow.executions.get(workspace_id, execution_id)
        if execution is None:
            raise AggregateNotFound("execution", execution_id)
        return execution

    async def _approval(
        self,
        uow: UnitOfWork,
        workspace_id: UUID,
        approval_id: ApprovalId,
    ) -> ApprovalRequest:
        approval = await uow.approvals.get(workspace_id, approval_id)
        if approval is None:
            raise AggregateNotFound("approval", approval_id)
        return approval

    async def _execution_approval(
        self,
        uow: UnitOfWork,
        workspace_id: UUID,
        execution: ExecutionRecord,
    ) -> ApprovalRequest | None:
        if execution.approval_id is None:
            return None
        return await self._approval(uow, workspace_id, execution.approval_id)

    async def _event(
        self,
        uow: UnitOfWork,
        workspace_id: UUID,
        execution: ExecutionRecord,
        event_type: str,
        actor: str,
        correlation_id: UUID,
        now: datetime,
        details: dict[str, object] | None = None,
    ) -> EventEnvelope:
        action = await uow.actions.get(workspace_id, execution.action_id)
        return EventEnvelope.create(
            event_type=event_type,
            schema_version=1,
            occurred_at=now,
            workspace_id=workspace_id,
            engagement_id=execution.engagement_id,
            aggregate_type="execution",
            aggregate_id=execution.id,
            aggregate_version=execution.version,
            actor=actor,
            correlation_id=correlation_id,
            payload={
                "state": execution.state.value,
                "action_id": str(execution.action_id),
                "action_kind": action.spec.kind if action is not None else None,
                "target": action.spec.target if action is not None else None,
                "reason": execution.close_reason,
                **(details or {}),
            },
        )
