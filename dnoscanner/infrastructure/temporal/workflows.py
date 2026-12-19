from __future__ import annotations

from collections.abc import Sequence
from datetime import timedelta
from typing import Any, TypeVar, cast

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError

from dnoscanner.application.actions import DispatchDecision, PreparedAction
from dnoscanner.contracts.sandbox import TaskSpec
from dnoscanner.contracts.workflows import (
    CommandReceipt,
    CommandState,
    IntentWorkflowInput,
    IntentWorkflowResult,
    IntentWorkflowStatus,
)
from dnoscanner.domain.ids import ExecutionId
from dnoscanner.domain.ledger import ExecutionRecord, ExecutionState
from dnoscanner.ports.execution import ExecutorOutcome, ExecutorResult

ActivityResult = TypeVar("ActivityResult")


@workflow.defn
class IntentWorkflow:
    def __init__(self) -> None:
        self._input_value: IntentWorkflowInput | None = None
        self._prepared: PreparedAction | None = None
        self._dispatch: DispatchDecision | None = None
        self._final: IntentWorkflowResult | None = None
        self._denied_execution: ExecutionRecord | None = None
        self._approval_decision: str | None = None
        self._paused = False
        self._aborted = False

    @workflow.run
    async def run(self, input: IntentWorkflowInput) -> IntentWorkflowResult:
        self._input_value = input
        workflow.patched("dnoscanner.intent.v1")
        workflow.patched("dnoscanner.intent.v2")
        workflow.patched("dnoscanner.intent.v3")
        self._prepared = await self._activity("prepare_action", input, result_type=PreparedAction)
        if self._prepared.approval is not None:
            try:
                await workflow.wait_condition(
                    lambda: self._approval_decision is not None or self._aborted,
                    timeout=timedelta(seconds=input.approval_timeout_seconds),
                    timeout_summary="operator-approval",
                )
            except TimeoutError:
                execution = await self._activity(
                    "expire_approval",
                    args=[input, self._prepared],
                    result_type=ExecutionRecord,
                )
                return await self._finish(execution.id, ExecutionState.FAILED, "Approval expired")

        if self._aborted:
            return await self._cancel(input, "Aborted by operator")
        if self._approval_decision == "denied":
            execution = self._require_denied_execution()
            return await self._finish(execution.id, ExecutionState.FAILED, "Operator denied the action")

        await workflow.wait_condition(lambda: not self._paused or self._aborted)
        if self._aborted:
            return await self._cancel(input, "Aborted by operator")

        try:
            self._dispatch = await self._activity(
                "dispatch_action",
                args=[input, self._prepared],
                result_type=DispatchDecision,
            )
        except ActivityError as exc:
            if not isinstance(exc.cause, ApplicationError) or exc.cause.type not in {"BudgetExceeded", "PolicyDenied"}:
                raise
            execution = await self._activity(
                "cancel_action",
                args=[input, self._prepared, exc.cause.message],
                result_type=ExecutionRecord,
            )
            return await self._finish(execution.id, ExecutionState.CANCELLED, execution.close_reason)
        try:
            result = await self._activity(
                "execute_action",
                args=[input, self._dispatch.execution.attempts[-1].number],
                result_type=ExecutorResult,
                maximum_attempts=1,
                start_to_close_timeout=self._execution_timeout(input),
                heartbeat_timeout=timedelta(seconds=20),
            )
        except ActivityError as exc:
            result = ExecutorResult(
                outcome=ExecutorOutcome.UNKNOWN if input.action.spec.side_effecting else ExecutorOutcome.FAILED,
                reason=f"Executor activity failed: {type(exc).__name__}",
            )
        execution = await self._activity(
            "complete_action",
            args=[input, self._dispatch, result],
            result_type=ExecutionRecord,
        )
        return await self._finish(execution.id, execution.state, execution.close_reason)

    @workflow.update
    async def approve(self, actor: str) -> CommandReceipt:
        prepared = self._require_prepared(require_approval=True)
        self._prepared = await self._activity(
            "approve_action",
            args=[self._input, prepared, actor],
            result_type=PreparedAction,
        )
        self._approval_decision = "approved"
        return self._receipt("Approval applied")

    @workflow.update
    async def deny(self, actor: str) -> CommandReceipt:
        prepared = self._require_prepared(require_approval=True)
        self._denied_execution = await self._activity(
            "deny_action",
            args=[self._input, prepared, actor],
            result_type=ExecutionRecord,
        )
        self._approval_decision = "denied"
        return self._receipt("Denial applied")

    @workflow.signal
    def request_pause(self) -> None:
        self._paused = True

    @workflow.signal
    def request_resume(self) -> None:
        self._paused = False

    @workflow.signal
    def request_abort(self) -> None:
        self._aborted = True

    @workflow.update
    def pause(self) -> CommandReceipt:
        self.request_pause()
        return self._receipt("Pause applied")

    @workflow.update
    def resume(self) -> CommandReceipt:
        self.request_resume()
        return self._receipt("Resume applied")

    @workflow.update
    def abort(self) -> CommandReceipt:
        self.request_abort()
        return self._receipt("Abort accepted")

    @workflow.query
    def status(self) -> IntentWorkflowStatus:
        if self._final is not None:
            return IntentWorkflowStatus(
                state=self._final.state,
                execution_id=self._final.execution_id,
                paused=self._paused,
                aborted=self._aborted,
            )
        execution_id = None
        approval_id = None
        state = None
        if self._prepared is not None:
            execution_id = self._prepared.execution.id
            state = self._prepared.execution.state
            approval_id = self._prepared.approval.id if self._prepared.approval is not None else None
        if self._dispatch is not None:
            state = self._dispatch.execution.state
        return IntentWorkflowStatus(
            state=state,
            execution_id=execution_id,
            approval_id=approval_id,
            paused=self._paused,
            aborted=self._aborted,
        )

    @property
    def _input(self) -> IntentWorkflowInput:
        if self._input_value is None:
            raise RuntimeError("Workflow input is not initialized")
        return self._input_value

    def _require_denied_execution(self) -> ExecutionRecord:
        if self._denied_execution is None:
            raise RuntimeError("Denied execution is not initialized")
        return self._denied_execution

    def _require_prepared(self, *, require_approval: bool = False) -> PreparedAction:
        if self._prepared is None:
            raise RuntimeError("Action is not prepared")
        if require_approval and self._prepared.approval is None:
            raise RuntimeError("Action is not waiting for approval")
        return self._prepared

    async def _cancel(self, input: IntentWorkflowInput, reason: str) -> IntentWorkflowResult:
        prepared = self._require_prepared()
        execution = await self._activity(
            "cancel_action",
            args=[input, prepared, reason],
            result_type=ExecutionRecord,
        )
        return await self._finish(execution.id, ExecutionState.CANCELLED, reason)

    async def _finish(
        self, execution_id: ExecutionId, state: ExecutionState, reason: str | None
    ) -> IntentWorkflowResult:
        await self._activity("complete_intent", args=[self._input, state], result_type=bool)
        self._final = IntentWorkflowResult(execution_id=execution_id, state=state, reason=reason)
        return self._final

    def _receipt(self, detail: str) -> CommandReceipt:
        return CommandReceipt(command_id=workflow.uuid4(), state=CommandState.APPLIED, detail=detail)

    @staticmethod
    def _execution_timeout(input: IntentWorkflowInput) -> timedelta:
        task_json = input.action.spec.parameters.get("task_json")
        if input.action.spec.kind == "sandbox.exec" and isinstance(task_json, str):
            task = TaskSpec.model_validate_json(task_json)
            return timedelta(seconds=task.timeout_seconds + 10)
        if input.action.spec.kind == "registration.run":
            timeout = input.action.spec.parameters.get("timeout_seconds")
            if isinstance(timeout, int | float):
                return timedelta(seconds=float(timeout) + 10)
        return timedelta(seconds=60)

    async def _activity(
        self,
        name: str,
        arg: Any = None,
        *,
        args: Sequence[Any] | None = None,
        result_type: type[ActivityResult],
        maximum_attempts: int = 3,
        start_to_close_timeout: timedelta = timedelta(seconds=30),
        heartbeat_timeout: timedelta | None = None,
    ) -> ActivityResult:
        if args is None:
            return cast(
                ActivityResult,
                await workflow.execute_activity(
                    name,
                    arg,
                    result_type=result_type,
                    start_to_close_timeout=start_to_close_timeout,
                    heartbeat_timeout=heartbeat_timeout,
                    retry_policy=RetryPolicy(maximum_attempts=maximum_attempts),
                ),
            )
        return cast(
            ActivityResult,
            await workflow.execute_activity(
                name,
                args=args,
                result_type=result_type,
                start_to_close_timeout=start_to_close_timeout,
                heartbeat_timeout=heartbeat_timeout,
                retry_policy=RetryPolicy(maximum_attempts=maximum_attempts),
            ),
        )
