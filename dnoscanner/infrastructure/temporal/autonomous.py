from __future__ import annotations

import asyncio
import contextlib
from datetime import timedelta
from uuid import uuid4

from temporalio import activity, workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ApplicationError, ChildWorkflowError
from temporalio.workflow import ParentClosePolicy

from dnoscanner.application.autonomous import AutonomousService
from dnoscanner.application.verification import VerificationResult
from dnoscanner.contracts.workflows import (
    AutonomousRoundResult,
    AutonomousWorkflowInput,
    AutonomousWorkflowStatus,
    IntentCompletion,
    IntentWorkflowInput,
    IntentWorkflowResult,
    VerificationWorkflowInput,
)
from dnoscanner.domain.finding import VerificationState
from dnoscanner.domain.ledger import ExecutionState
from dnoscanner.domain.planning import CompletionStatus

from .verification import VerificationWorkflow
from .workflows import IntentWorkflow


class AutonomousActivities:
    def __init__(self, service: AutonomousService) -> None:
        self._service = service

    @activity.defn
    async def round(self, input: AutonomousWorkflowInput) -> AutonomousRoundResult:
        return await self._service.round(input, actor="autonomous", correlation_id=uuid4())

    @activity.defn
    async def complete(self, input: AutonomousWorkflowInput, completions: tuple[IntentCompletion, ...]) -> None:
        await self._service.complete_intents(input, completions, actor="autonomous", correlation_id=uuid4())


@workflow.defn
class AutonomousWorkflow:
    def __init__(self) -> None:
        self._rounds = 0
        self._completed = 0
        self._failed = 0
        self._completed_verifications = 0
        self._confirmed_findings = 0
        self._paused = False
        self._aborted = False
        self._notified = False
        self._state = CompletionStatus.IN_PROGRESS
        self._children: dict[str, workflow.ChildWorkflowHandle[IntentWorkflow, IntentWorkflowResult]] = {}

    @workflow.run
    async def run(self, input: AutonomousWorkflowInput) -> AutonomousWorkflowStatus:
        workflow.patched("dnoscanner.autonomous.v1")
        while self._rounds < input.max_rounds and not self._aborted:
            await workflow.wait_condition(lambda: not self._paused or self._aborted)
            if self._aborted:
                break
            self._notified = False
            result = await workflow.execute_activity(
                "round",
                input,
                result_type=AutonomousRoundResult,
                start_to_close_timeout=timedelta(seconds=120),
                retry_policy=RetryPolicy(maximum_attempts=3),
            )
            self._rounds += 1
            self._state = result.status
            if result.submissions:
                completions = await self._execute_children(result)
                await workflow.execute_activity(
                    "complete",
                    args=[input, completions],
                    start_to_close_timeout=timedelta(seconds=30),
                    retry_policy=RetryPolicy(maximum_attempts=3),
                )
            if result.verifications:
                await self._execute_verifications(result.verifications)
            if result.status in {
                CompletionStatus.COMPLETED,
                CompletionStatus.COMPLETED_WITH_GAPS,
                CompletionStatus.BUDGET_EXHAUSTED,
                CompletionStatus.ABORTED,
            }:
                break
            if result.submissions or result.verifications:
                continue
            with contextlib.suppress(TimeoutError):
                await workflow.wait_condition(
                    lambda: self._notified or self._aborted,
                    timeout=timedelta(seconds=input.round_interval_seconds),
                )
        if self._aborted:
            for handle in self._children.values():
                handle.cancel()
            self._state = CompletionStatus.ABORTED
        return self.status()

    async def _execute_children(self, result: AutonomousRoundResult) -> tuple[IntentCompletion, ...]:
        handles = []
        for submission in result.submissions:
            child_id = f"intent-{submission.action.id}"
            handle = await workflow.start_child_workflow(
                IntentWorkflow.run,
                submission,
                id=child_id,
                parent_close_policy=ParentClosePolicy.REQUEST_CANCEL,
            )
            self._children[child_id] = handle
            handles.append((submission, handle))

        async def wait_for_child(
            submission: IntentWorkflowInput,
            handle: workflow.ChildWorkflowHandle[IntentWorkflow, IntentWorkflowResult],
        ) -> IntentCompletion:
            child_id = f"intent-{submission.action.id}"
            try:
                outcome = await handle
                state = outcome.state
            except ChildWorkflowError:
                state = ExecutionState.FAILED
            finally:
                self._children.pop(child_id, None)
            if state == ExecutionState.SUCCEEDED:
                self._completed += 1
            else:
                self._failed += 1
            return IntentCompletion(intent_id=submission.action.intent_id, state=state)

        return tuple(await asyncio.gather(*(wait_for_child(submission, handle) for submission, handle in handles)))

    async def _execute_verifications(self, submissions: tuple[VerificationWorkflowInput, ...]) -> None:
        handles = []
        for submission in submissions:
            handle = await workflow.start_child_workflow(
                VerificationWorkflow.run,
                submission,
                id=f"verification-{submission.run_id}",
                parent_close_policy=ParentClosePolicy.REQUEST_CANCEL,
            )
            handles.append(handle)

        async def wait_for_verification(
            handle: workflow.ChildWorkflowHandle[VerificationWorkflow, VerificationResult],
        ) -> None:
            try:
                outcome = await handle
            except ChildWorkflowError:
                return
            self._completed_verifications += 1
            if outcome.finding.verification == VerificationState.CONFIRMED:
                self._confirmed_findings += 1

        await asyncio.gather(*(wait_for_verification(handle) for handle in handles))

    @workflow.signal
    def notify(self, reason: str = "state_changed") -> None:
        del reason
        self._notified = True

    @workflow.update
    async def pause(self) -> str:
        self._paused = True
        for handle in self._children.values():
            await handle.signal(IntentWorkflow.request_pause)
        return "Autonomous workflow paused"

    @workflow.update
    async def resume(self) -> str:
        self._paused = False
        for handle in self._children.values():
            await handle.signal(IntentWorkflow.request_resume)
        return "Autonomous workflow resumed"

    @workflow.update
    async def abort(self) -> str:
        self._aborted = True
        for handle in tuple(self._children.values()):
            try:
                await handle.signal(IntentWorkflow.request_abort)
            except ApplicationError as exc:
                if exc.type != "ExternalWorkflowExecutionNotFound":
                    raise
        return "Autonomous workflow abort accepted"

    @workflow.query
    def status(self) -> AutonomousWorkflowStatus:
        return AutonomousWorkflowStatus(
            rounds=self._rounds,
            completed_intents=self._completed,
            failed_intents=self._failed,
            completed_verifications=self._completed_verifications,
            confirmed_findings=self._confirmed_findings,
            paused=self._paused,
            aborted=self._aborted,
            state=self._state,
        )
