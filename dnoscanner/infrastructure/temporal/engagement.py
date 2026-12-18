from __future__ import annotations

from temporalio import workflow
from temporalio.exceptions import ChildWorkflowError
from temporalio.workflow import ParentClosePolicy

from dnoscanner.contracts.workflows import (
    CommandReceipt,
    CommandState,
    EngagementWorkflowInput,
    EngagementWorkflowResult,
    EngagementWorkflowStatus,
    IntentWorkflowInput,
    IntentWorkflowResult,
)
from dnoscanner.domain.engagement import EngagementState
from dnoscanner.domain.ledger import ExecutionState

from .workflows import IntentWorkflow


@workflow.defn
class EngagementWorkflow:
    def __init__(self) -> None:
        self._input: EngagementWorkflowInput | None = None
        self._pending: list[IntentWorkflowInput] = []
        self._known_ids: set[str] = set()
        self._children: dict[str, workflow.ChildWorkflowHandle[IntentWorkflow, IntentWorkflowResult]] = {}
        self._collected_ids: set[str] = set()
        self._child_states: dict[str, str] = {}
        self._paused = False
        self._aborted = False
        self._complete_requested = False
        self._completed = 0
        self._failed = 0
        self._unknown = 0
        self._generation_events = 0

    @workflow.run
    async def run(self, input: EngagementWorkflowInput) -> EngagementWorkflowResult:
        workflow.patched("dnoscanner.engagement.v1")
        self._input = input
        self._completed = input.completed_intents
        self._failed = input.failed_intents
        self._unknown = input.unknown_intents
        self._generation_events = input.generation_events
        while True:
            if self._aborted:
                await self._cancel_children()
                await self._collect_child_results()
                return self._result(EngagementState.ABORTED)
            while self._pending and not self._paused:
                child_input = self._pending.pop(0)
                await self._start_child(child_input)
            if self._complete_requested and not self._pending:
                await self._collect_child_results()
                if self._generation_events >= 1000:
                    workflow.continue_as_new(
                        EngagementWorkflowInput(
                            workspace_id=input.workspace_id,
                            engagement_id=input.engagement_id,
                            completed_intents=self._completed,
                            failed_intents=self._failed,
                            unknown_intents=self._unknown,
                            generation=input.generation + 1,
                        )
                    )
                return self._result(EngagementState.COMPLETED)
            await workflow.wait_condition(
                lambda: (
                    self._aborted
                    or (self._pending and not self._paused)
                    or (self._complete_requested and not self._pending)
                )
            )

    @workflow.update
    def submit_intent(self, input: IntentWorkflowInput) -> CommandReceipt:
        parent = self._require_input()
        if input.workspace_id != parent.workspace_id or input.engagement_id != parent.engagement_id:
            raise ValueError("Intent belongs to another engagement")
        if self._aborted or self._complete_requested:
            raise ValueError("Engagement no longer accepts intents")
        child_id = f"intent-{input.action.id}"
        if child_id not in self._known_ids:
            self._known_ids.add(child_id)
            self._pending.append(input)
        return self._receipt(f"Intent accepted: {child_id}")

    @workflow.update
    async def pause(self) -> CommandReceipt:
        self._paused = True
        for handle in self._children.values():
            await handle.signal(IntentWorkflow.request_pause)
        return self._receipt("Engagement and child intents paused")

    @workflow.update
    async def resume(self) -> CommandReceipt:
        self._paused = False
        for handle in self._children.values():
            await handle.signal(IntentWorkflow.request_resume)
        return self._receipt("Engagement and child intents resumed")

    @workflow.update
    def abort(self) -> CommandReceipt:
        self._aborted = True
        return self._receipt("Engagement abort accepted")

    @workflow.update
    def complete(self) -> CommandReceipt:
        self._complete_requested = True
        return self._receipt("Engagement completion requested")

    @workflow.query
    def status(self) -> EngagementWorkflowStatus:
        return EngagementWorkflowStatus(
            state=EngagementState.ABORTED
            if self._aborted
            else EngagementState.PAUSED
            if self._paused
            else EngagementState.RUNNING,
            pending_intents=len(self._pending),
            child_states=dict(self._child_states),
            paused=self._paused,
            generation=self._require_input().generation,
        )

    async def _start_child(self, input: IntentWorkflowInput) -> None:
        child_id = f"intent-{input.action.id}"
        handle = await workflow.start_child_workflow(
            IntentWorkflow.run,
            input,
            id=child_id,
            parent_close_policy=ParentClosePolicy.REQUEST_CANCEL,
        )
        self._children[child_id] = handle
        self._child_states[child_id] = "dispatched"

    async def _collect_child_results(self) -> None:
        for child_id, handle in self._children.items():
            if child_id in self._collected_ids:
                continue
            try:
                result: IntentWorkflowResult = await handle
            except ChildWorkflowError:
                self._child_states[child_id] = ExecutionState.FAILED.value
                self._failed += 1
            else:
                self._child_states[child_id] = result.state.value
                if result.state == ExecutionState.SUCCEEDED:
                    self._completed += 1
                elif result.state == ExecutionState.UNKNOWN_OUTCOME:
                    self._unknown += 1
                else:
                    self._failed += 1
            self._collected_ids.add(child_id)
            self._generation_events += 1

    async def _cancel_children(self) -> None:
        for child_id, handle in self._children.items():
            if child_id not in self._collected_ids:
                handle.cancel()

    def _require_input(self) -> EngagementWorkflowInput:
        if self._input is None:
            raise RuntimeError("Engagement input is not initialized")
        return self._input

    def _result(self, state: EngagementState) -> EngagementWorkflowResult:
        return EngagementWorkflowResult(
            state=state,
            completed_intents=self._completed,
            failed_intents=self._failed,
            unknown_intents=self._unknown,
            generation=self._require_input().generation,
        )

    def _receipt(self, detail: str) -> CommandReceipt:
        return CommandReceipt(command_id=workflow.uuid4(), state=CommandState.APPLIED, detail=detail)
