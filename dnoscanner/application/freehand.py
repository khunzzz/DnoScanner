from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from pathlib import Path
from uuid import UUID, uuid4

from dnoscanner.application.errors import AggregateNotFound
from dnoscanner.application.evidence import EvidenceService
from dnoscanner.application.sandbox import SandboxService
from dnoscanner.application.unit_of_work import UnitOfWork
from dnoscanner.contracts.events import EventEnvelope
from dnoscanner.contracts.sandbox import NetworkProfile, SandboxBackend, SandboxResources
from dnoscanner.domain.engagement import EngagementState
from dnoscanner.domain.evidence import EvidenceRole
from dnoscanner.domain.ids import BudgetId, EngagementId, EvidenceId, WorkspaceId
from dnoscanner.ports.clock import Clock
from dnoscanner.ports.freehand import (
    FreehandMeter,
    FreehandModel,
    FreehandResult,
    FreehandTaskRunner,
    ShellResult,
)


class FreehandService:
    def __init__(
        self,
        uow_factory: Callable[[], UnitOfWork],
        sandbox: SandboxService,
        model: FreehandModel,
        runner: FreehandTaskRunner,
        evidence: EvidenceService,
        clock: Clock,
        memory_root: Path,
        *,
        backend: SandboxBackend,
        image_digest: str,
        network: NetworkProfile,
        max_runtime_seconds: float = 1800,
        max_command_timeout_seconds: float = 3600,
    ) -> None:
        self._uow_factory = uow_factory
        self._sandbox = sandbox
        self._model = model
        self._runner = runner
        self._evidence = evidence
        self._clock = clock
        self._memory_root = memory_root
        self._backend = backend
        self._image_digest = image_digest
        self._network = network
        self._max_runtime = max_runtime_seconds
        self._max_command_timeout = max_command_timeout_seconds

    async def run(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        budget_id: BudgetId,
        goal: str,
        *,
        authorized: bool,
        actor: str,
        correlation_id: UUID,
    ) -> FreehandResult:
        if not authorized:
            raise ValueError("Freehand execution requires explicit operator authorization")
        if not goal.strip():
            raise ValueError("Freehand goal must not be empty")
        async with self._uow_factory() as uow:
            engagement = await uow.engagements.get(workspace_id, engagement_id)
            if engagement is None:
                raise AggregateNotFound("engagement", engagement_id)
            if engagement.state != EngagementState.RUNNING:
                raise ValueError("Engagement must be running")
            await uow.commit()
        run_id = uuid4()
        memory = self._memory_root / str(run_id)
        memory.mkdir(mode=0o700, parents=True)
        context_file = memory / "CONTEXT.md"
        context_file.write_text(f"# Working context\n\nGoal: {goal}\n\nEdit this file as needed.\n")
        started = time.monotonic()
        actions = 0

        async def shell(command: tuple[str, ...], timeout_seconds: float) -> ShellResult:
            nonlocal actions
            remaining = max(0.0, self._max_runtime - (time.monotonic() - started))
            if remaining <= 0:
                raise TimeoutError("Freehand runtime budget is exhausted")
            timeout = min(timeout_seconds, self._max_command_timeout, remaining)
            if timeout <= 0:
                raise ValueError("Command timeout must be positive")
            submission = await self._sandbox.run(
                workspace_id,
                engagement_id,
                budget_id,
                backend=self._backend,
                image_digest=self._image_digest,
                command=command,
                resources=SandboxResources(),
                network=self._network,
                memory_id=run_id,
                approval_exempt=True,
                timeout_seconds=timeout,
                actor="freehand",
                correlation_id=correlation_id,
            )
            result = await self._runner.run(submission)
            actions += 1
            meter = FreehandMeter(
                actions=actions,
                elapsed_seconds=time.monotonic() - started,
                remaining_seconds=max(0.0, self._max_runtime - (time.monotonic() - started)),
            )
            return result.model_copy(
                update={
                    "stdout": self._bounded(result.stdout),
                    "stderr": self._bounded(result.stderr) + f"\n\n[meter] {meter.model_dump_json()}",
                }
            )

        prompt = (
            f"Goal:\n{goal}\n\n"
            f"Editable memory file: /work/memory/CONTEXT.md\n"
            f"Initial memory:\n{context_file.read_text()}"
        )
        response = await asyncio.wait_for(self._model.run(prompt, shell), timeout=self._max_runtime)
        evidence_ids = await self._capture_memory(workspace_id, engagement_id, run_id, actor, correlation_id)
        async with self._uow_factory() as uow:
            engagement = await uow.engagements.get(workspace_id, engagement_id)
            if engagement is None:
                raise AggregateNotFound("engagement", engagement_id)
            await uow.events.append(
                workspace_id,
                EventEnvelope.create(
                    event_type="freehand.completed",
                    schema_version=1,
                    occurred_at=self._clock.now(),
                    workspace_id=workspace_id,
                    engagement_id=engagement_id,
                    aggregate_type="freehand_run",
                    aggregate_id=run_id,
                    aggregate_version=1,
                    actor=actor,
                    correlation_id=correlation_id,
                    payload={
                        "model_id": response.telemetry.model_id,
                        "actions": actions,
                        "completion_requested": response.response.completion_requested,
                        "input_tokens": response.telemetry.input_tokens,
                        "output_tokens": response.telemetry.output_tokens,
                        "evidence_count": len(evidence_ids),
                    },
                ),
            )
            await uow.commit()
        return FreehandResult(
            run_id=run_id,
            model_id=response.telemetry.model_id,
            response=response.response,
            actions=actions,
            evidence_ids=evidence_ids,
            telemetry=response.telemetry,
        )

    async def _capture_memory(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        run_id: UUID,
        actor: str,
        correlation_id: UUID,
    ) -> tuple[EvidenceId, ...]:
        evidence_ids = []
        files = sorted((self._memory_root / str(run_id)).rglob("*"))
        for path in files:
            if path.is_symlink() or not path.is_file() or path.stat().st_size > 1_000_000:
                continue
            evidence = await self._evidence.capture(
                workspace_id,
                engagement_id,
                path.read_bytes(),
                "text/markdown",
                "freehand",
                EvidenceRole.CONTEXT,
                "freehand.memory",
                source_action_id=None,
                asset_ids=(),
                scope_version=await self._scope_version(workspace_id, engagement_id),
                target_build="unknown",
                session_version=str(run_id),
                acl=("sensitive",),
                actor=actor,
                correlation_id=correlation_id,
            )
            evidence_ids.append(evidence.id)
        return tuple(evidence_ids)

    async def _scope_version(self, workspace_id: WorkspaceId, engagement_id: EngagementId) -> int:
        async with self._uow_factory() as uow:
            engagement = await uow.engagements.get(workspace_id, engagement_id)
            await uow.commit()
        if engagement is None:
            raise AggregateNotFound("engagement", engagement_id)
        return engagement.scope.version

    @staticmethod
    def _bounded(value: str) -> str:
        if len(value.encode("utf-8")) <= 12_000:
            return value
        return value.encode("utf-8")[:12_000].decode("utf-8", errors="ignore") + "\n[truncated]"
