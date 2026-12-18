from __future__ import annotations

from datetime import datetime
from pathlib import Path
from uuid import uuid4

import pytest

from dnoscanner.application.evaluation import compare_agent_modes
from dnoscanner.application.freehand import FreehandService
from dnoscanner.application.planning import PlanningResult
from dnoscanner.application.sandbox import SandboxService
from dnoscanner.contracts.sandbox import NetworkProfile, SandboxBackend, TaskSpec
from dnoscanner.domain.budget import Usage
from dnoscanner.domain.common import Fingerprint
from dnoscanner.domain.engagement import Engagement, Goal, Scope
from dnoscanner.domain.ids import new_id
from dnoscanner.domain.planning import CompletionDecision, CompletionStatus
from dnoscanner.infrastructure.persistence.memory import InMemoryState, InMemoryUnitOfWork
from dnoscanner.ports.freehand import FreehandModelResult, FreehandResponse, ShellResult


class FixedClock:
    def __init__(self, now: datetime) -> None:
        self.value = now

    def now(self) -> datetime:
        return self.value


class FakeModel:
    async def run(self, prompt: str, shell) -> FreehandModelResult:
        from dnoscanner.contracts.context import LLMCallTelemetry

        await shell(("bash", "-lc", "echo learned > /work/memory/NOTE.md"), 100)
        await shell(("bash", "-lc", "cat /work/memory/NOTE.md"), 100)
        return FreehandModelResult(
            response=FreehandResponse(summary="done", completion_requested=True),
            telemetry=LLMCallTelemetry(
                model_id="fake-freehand",
                state_hash=Fingerprint.create("test", "state"),
                context_hash=Fingerprint.create("test", "context"),
                compiler_version="freehand-v1",
                prompt_version="freehand-v1",
                input_tokens=100,
                output_tokens=20,
                duration_ms=50,
                validated_outcome="schema_validated",
            ),
        )


class FakeRunner:
    def __init__(self, memory_root: Path) -> None:
        self.memory_root = memory_root
        self.tasks: list[TaskSpec] = []

    async def run(self, submission) -> ShellResult:
        task = TaskSpec.model_validate_json(submission.input.action.spec.parameters["task_json"])
        self.tasks.append(task)
        assert submission.input.action.spec.approval_exempt
        memory = self.memory_root / str(task.memory_id)
        command = task.command[-1]
        if command.startswith("echo learned"):
            (memory / "NOTE.md").write_text("learned-secret")
        content = (memory / "NOTE.md").read_text()
        return ShellResult(exit_code=0, stdout=content, stderr="", status="succeeded")


@pytest.mark.asyncio
async def test_freehand_shell_memory_timeout_and_metrics(scope: Scope, now: datetime, tmp_path: Path) -> None:
    state = InMemoryState()
    workspace_id = new_id()
    engagement = (
        Engagement.create(workspace_id, "lab", scope, created_at=now)
        .with_goals((Goal.create("goal", "proof"),), now)
        .mark_ready(now)
        .start(now)
    )
    async with InMemoryUnitOfWork(state) as uow:
        await uow.engagements.add(workspace_id, engagement)
        await uow.commit()
    budget = Usage(actions=10, side_effects=10)
    from dnoscanner.application.actions import ActionService

    budget_account = await ActionService(lambda: InMemoryUnitOfWork(state), FixedClock(now)).create_budget(
        workspace_id, engagement.id, budget, actor="operator", correlation_id=uuid4()
    )
    from dnoscanner.application.evidence import EvidenceService
    from dnoscanner.infrastructure.artifacts.local import LocalArtifactStore

    evidence = EvidenceService(
        lambda: InMemoryUnitOfWork(state), LocalArtifactStore(tmp_path / "artifacts"), FixedClock(now)
    )
    runner = FakeRunner(tmp_path / "memory")
    service = FreehandService(
        lambda: InMemoryUnitOfWork(state),
        SandboxService(lambda: InMemoryUnitOfWork(state), FixedClock(now)),
        FakeModel(),
        runner,
        evidence,
        FixedClock(now),
        tmp_path / "memory",
        backend=SandboxBackend.DOCKER,
        image_digest="python@sha256:" + "a" * 64,
        network=NetworkProfile(),
        max_runtime_seconds=1800,
        max_command_timeout_seconds=10,
    )

    result = await service.run(
        workspace_id,
        engagement.id,
        budget_account.id,
        "Investigate",
        authorized=True,
        actor="operator",
        correlation_id=uuid4(),
    )

    assert result.actions == 2
    assert result.response.completion_requested
    assert len(result.evidence_ids) == 2
    assert {task.memory_id for task in runner.tasks} == {result.run_id}
    assert all(task.timeout_seconds == 10 for task in runner.tasks)
    assert all(b"learned-secret" not in event.to_canonical_bytes() for event in state.events)
    planning = PlanningResult(
        decision=CompletionDecision(CompletionStatus.COMPLETED, "done"),
        recovery=None,
        planner_called=True,
        accepted_intent_ids=(),
        duplicate_count=0,
        state_hash=Fingerprint.create("test", "planning"),
        telemetry=result.telemetry,
    )
    report = compare_agent_modes(result, planning)
    assert report.freehand_tokens == 120 and report.token_delta == 0


@pytest.mark.asyncio
async def test_freehand_requires_operator_authorization(scope: Scope, now: datetime, tmp_path: Path) -> None:
    state = InMemoryState()
    workspace_id = new_id()
    engagement = (
        Engagement.create(workspace_id, "lab", scope, created_at=now)
        .with_goals((Goal.create("goal", "proof"),), now)
        .mark_ready(now)
        .start(now)
    )
    async with InMemoryUnitOfWork(state) as uow:
        await uow.engagements.add(workspace_id, engagement)
        await uow.commit()
    from dnoscanner.application.actions import ActionService
    from dnoscanner.application.evidence import EvidenceService
    from dnoscanner.infrastructure.artifacts.local import LocalArtifactStore

    actions = ActionService(lambda: InMemoryUnitOfWork(state), FixedClock(now))
    budget = await actions.create_budget(
        workspace_id, engagement.id, Usage(actions=1), actor="operator", correlation_id=uuid4()
    )
    service = FreehandService(
        lambda: InMemoryUnitOfWork(state),
        SandboxService(lambda: InMemoryUnitOfWork(state), FixedClock(now)),
        FakeModel(),
        FakeRunner(tmp_path / "memory"),
        EvidenceService(lambda: InMemoryUnitOfWork(state), LocalArtifactStore(tmp_path / "artifacts"), FixedClock(now)),
        FixedClock(now),
        tmp_path / "memory",
        backend=SandboxBackend.DOCKER,
        image_digest="python@sha256:" + "a" * 64,
        network=NetworkProfile(),
    )
    with pytest.raises(ValueError, match="authorization"):
        await service.run(
            workspace_id,
            engagement.id,
            budget.id,
            "Investigate",
            authorized=False,
            actor="operator",
            correlation_id=uuid4(),
        )
