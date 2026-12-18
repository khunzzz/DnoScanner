from __future__ import annotations

from collections.abc import Callable

from temporalio.client import Client

from dnoscanner.application.unit_of_work import UnitOfWork
from dnoscanner.contracts.submissions import ActionSubmission
from dnoscanner.ports.artifacts import ArtifactStore
from dnoscanner.ports.freehand import ShellResult

from .workflows import IntentWorkflow


class TemporalFreehandRunner:
    def __init__(
        self,
        client: Client,
        task_queue: str,
        uow_factory: Callable[[], UnitOfWork],
        artifacts: ArtifactStore,
    ) -> None:
        self._client = client
        self._task_queue = task_queue
        self._uow_factory = uow_factory
        self._artifacts = artifacts

    async def run(self, submission: ActionSubmission) -> ShellResult:
        handle = await self._client.start_workflow(
            IntentWorkflow.run,
            submission.input,
            id=submission.workflow_id,
            task_queue=self._task_queue,
        )
        result = await handle.result()
        async with self._uow_factory() as uow:
            execution = await uow.executions.get(submission.input.workspace_id, result.execution_id)
            observation = (
                await uow.observations.get(submission.input.workspace_id, execution.observation_id)
                if execution is not None and execution.observation_id is not None
                else None
            )
            if observation is None:
                await uow.commit()
                return ShellResult(
                    exit_code=None,
                    stdout="",
                    stderr=result.reason or "Sandbox execution produced no observation",
                    status=result.state.value,
                )
            artifacts = []
            for evidence_id in observation.evidence_ids:
                evidence = await uow.evidence.get(submission.input.workspace_id, evidence_id)
                if evidence is not None and evidence.artifact.media_type == "text/plain":
                    artifacts.append((await self._artifacts.get(evidence.artifact)).decode("utf-8", errors="replace"))
            events = await uow.events.list(submission.input.workspace_id, submission.input.engagement_id)
            await uow.commit()
        event = next(
            (
                item
                for item in reversed(events)
                if item.event_type == "sandbox.completed" and item.aggregate_id == observation.id
            ),
            None,
        )
        exit_code = event.payload.get("exit_code") if event is not None else None
        return ShellResult(
            exit_code=exit_code if isinstance(exit_code, int) else None,
            stdout=artifacts[0] if artifacts else "",
            stderr=artifacts[1] if len(artifacts) > 1 else "",
            status=result.state.value,
        )
