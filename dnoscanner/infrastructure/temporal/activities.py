from __future__ import annotations

import asyncio
from datetime import timedelta
from uuid import uuid4

from temporalio import activity
from temporalio.exceptions import ApplicationError as TemporalApplicationError

from dnoscanner.application.actions import ActionService, BudgetExceeded, DispatchDecision, PolicyDenied, PreparedAction
from dnoscanner.contracts.workflows import IntentWorkflowInput
from dnoscanner.domain.ledger import ExecutionRecord, ExecutionState
from dnoscanner.ports.clock import Clock
from dnoscanner.ports.execution import ActionExecutor, ExecutorOutcome, ExecutorResult


class CoreActivities:
    def __init__(self, actions: ActionService, executor: ActionExecutor, clock: Clock) -> None:
        self._actions = actions
        self._executor = executor
        self._clock = clock

    @activity.defn
    async def prepare_action(self, input: IntentWorkflowInput) -> PreparedAction:
        return await self._actions.prepare(
            input.workspace_id,
            input.engagement_id,
            input.action,
            approval_expires_at=self._clock.now() + timedelta(seconds=input.approval_ttl_seconds),
            origin=input.origin,
            tcp_target=input.tcp_target,
            requires_approval=input.requires_approval,
            actor=input.actor,
            correlation_id=uuid4(),
        )

    @activity.defn
    async def approve_action(self, input: IntentWorkflowInput, prepared: PreparedAction, actor: str) -> PreparedAction:
        if prepared.approval is None:
            raise ValueError("Action has no approval request")
        return await self._actions.approve(
            input.workspace_id,
            input.engagement_id,
            prepared.execution.id,
            prepared.approval.id,
            prepared.execution.version,
            prepared.approval.version,
            actor=actor,
            correlation_id=uuid4(),
        )

    @activity.defn
    async def deny_action(self, input: IntentWorkflowInput, prepared: PreparedAction, actor: str) -> ExecutionRecord:
        if prepared.approval is None:
            raise ValueError("Action has no approval request")
        return await self._actions.deny(
            input.workspace_id,
            input.engagement_id,
            prepared.execution.id,
            prepared.approval.id,
            prepared.execution.version,
            prepared.approval.version,
            actor=actor,
            correlation_id=uuid4(),
        )

    @activity.defn
    async def expire_approval(self, input: IntentWorkflowInput, prepared: PreparedAction) -> ExecutionRecord:
        if prepared.approval is None:
            raise ValueError("Action has no approval request")
        return await self._actions.expire(
            input.workspace_id,
            input.engagement_id,
            prepared.execution.id,
            prepared.approval.id,
            prepared.execution.version,
            prepared.approval.version,
            actor="system",
            correlation_id=uuid4(),
        )

    @activity.defn
    async def cancel_action(self, input: IntentWorkflowInput, prepared: PreparedAction, reason: str) -> ExecutionRecord:
        return await self._actions.cancel(
            input.workspace_id,
            prepared.execution.id,
            prepared.execution.version,
            expected_approval_version=prepared.approval.version if prepared.approval is not None else None,
            reason=reason,
            actor="operator",
            correlation_id=uuid4(),
        )

    @activity.defn
    async def dispatch_action(self, input: IntentWorkflowInput, prepared: PreparedAction) -> DispatchDecision:
        try:
            return await self._actions.mark_dispatched(
                input.workspace_id,
                input.engagement_id,
                prepared.execution.id,
                prepared.execution.version,
                input.budget_id,
                input.budget_version,
                input.estimate,
                activity.info().activity_id,
                origin=input.origin,
                tcp_target=input.tcp_target,
                actor=input.actor,
                correlation_id=uuid4(),
            )
        except (BudgetExceeded, PolicyDenied) as exc:
            raise TemporalApplicationError(str(exc), type=type(exc).__name__, non_retryable=True) from exc

    @activity.defn
    async def execute_action(self, action: IntentWorkflowInput, attempt: int) -> ExecutorResult:
        correlation_id = uuid4()
        context = await self._actions.execution_context(
            action.workspace_id,
            action.engagement_id,
            correlation_id=correlation_id,
        )

        async def heartbeat() -> None:
            while True:
                activity.heartbeat({"action_id": str(action.action.id), "attempt": attempt})
                await asyncio.sleep(5)

        heartbeat_task = asyncio.create_task(heartbeat())
        try:
            return await self._executor.execute(action.action, attempt, context)
        finally:
            heartbeat_task.cancel()
            await asyncio.gather(heartbeat_task, return_exceptions=True)

    @activity.defn
    async def complete_intent(self, input: IntentWorkflowInput, state: ExecutionState) -> bool:
        return await self._actions.complete_intent(
            input.workspace_id,
            input.action.intent_id,
            state,
            actor=input.actor,
            correlation_id=uuid4(),
        )

    @activity.defn
    async def complete_action(
        self,
        input: IntentWorkflowInput,
        dispatch: DispatchDecision,
        result: ExecutorResult,
    ) -> ExecutionRecord:
        if result.outcome == ExecutorOutcome.SUCCEEDED:
            if result.observation_id is None:
                raise ValueError("Successful execution requires an observation")
            return await self._actions.record_success(
                input.workspace_id,
                dispatch.execution.id,
                dispatch.execution.version,
                input.budget_id,
                input.budget_version + 1,
                result.actual,
                result.receipt,
                result.observation_id,
                actor=input.actor,
                correlation_id=uuid4(),
            )
        if result.outcome == ExecutorOutcome.UNKNOWN:
            return await self._actions.mark_unknown(
                input.workspace_id,
                dispatch.execution.id,
                dispatch.execution.version,
                result.reason or "Executor outcome is unknown",
                actor=input.actor,
                correlation_id=uuid4(),
            )
        return await self._actions.record_failure(
            input.workspace_id,
            dispatch.execution.id,
            dispatch.execution.version,
            input.budget_id,
            input.budget_version + 1,
            result.reason or "Executor failed",
            actor=input.actor,
            correlation_id=uuid4(),
        )
