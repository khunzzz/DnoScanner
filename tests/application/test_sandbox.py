from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from dnoscanner.composition import in_memory_web
from dnoscanner.contracts.sandbox import (
    SandboxBackend,
    SandboxCapabilities,
    SandboxOutput,
    SandboxResult,
    SandboxStatus,
    TaskSpec,
)
from dnoscanner.domain.budget import Usage
from dnoscanner.domain.engagement import Goal, Scope
from dnoscanner.domain.evidence import EvidenceRole
from dnoscanner.domain.ledger import ExecutionState
from dnoscanner.infrastructure.persistence.memory import InMemoryUnitOfWork
from dnoscanner.ports.execution import ExecutorOutcome
from dnoscanner.ports.sandbox import SandboxHealth


class FixedClock:
    def __init__(self, now: datetime) -> None:
        self.value = now

    def now(self) -> datetime:
        return self.value


class NoTransport:
    async def send(self, *args, **kwargs):
        raise AssertionError("HTTP is not expected")


class FakeProvider:
    def __init__(self) -> None:
        self.tasks: list[TaskSpec] = []

    def capabilities(self) -> SandboxCapabilities:
        return SandboxCapabilities(backend=SandboxBackend.DOCKER, hardened=False)

    async def health(self) -> SandboxHealth:
        return SandboxHealth(available=True)

    async def run(self, task: TaskSpec, context=None) -> SandboxResult:
        self.tasks.append(task)
        return SandboxResult(
            status=SandboxStatus.SUCCEEDED,
            exit_code=0,
            stdout=b"sandbox stdout",
            stderr=b"",
            outputs=(SandboxOutput(name="result.txt", payload=b"verified output", media_type="text/plain"),),
            receipt=f"dnoscanner-{task.id}",
            duration_ms=5,
        )


@pytest.mark.asyncio
async def test_sandbox_task_uses_approval_ledger_and_immutable_evidence(
    scope: Scope,
    now: datetime,
    tmp_path: Path,
) -> None:
    provider = FakeProvider()
    core = in_memory_web(
        tmp_path / "artifacts",
        FixedClock(now),
        transport=NoTransport(),
        sandbox_providers={SandboxBackend.DOCKER: provider},
    )
    workspace = await core.engagements.create_workspace("client", actor="operator", correlation_id=uuid4())
    engagement = await core.engagements.create_engagement(
        workspace.id,
        "lab",
        scope,
        (Goal.create("Sandbox", "Execute pinned tool"),),
        actor="operator",
        correlation_id=uuid4(),
    )
    engagement = await core.engagements.mark_ready(
        workspace.id, engagement.id, engagement.version, actor="operator", correlation_id=uuid4()
    )
    engagement = await core.engagements.start(
        workspace.id, engagement.id, engagement.version, actor="operator", correlation_id=uuid4()
    )
    budget = await core.actions.create_budget(
        workspace.id, engagement.id, Usage(actions=2, side_effects=2), actor="operator", correlation_id=uuid4()
    )
    input_evidence = await core.evidence.capture(
        workspace.id,
        engagement.id,
        b"input bytes",
        "text/plain",
        "sandbox",
        EvidenceRole.CONTEXT,
        "test",
        source_action_id=None,
        asset_ids=(),
        scope_version=1,
        target_build="unknown",
        session_version="unknown",
        actor="operator",
        correlation_id=uuid4(),
    )
    assert core.vault is not None and core.sandbox is not None
    secret = await core.vault.create(engagement.id, b"sandbox-secret")

    submission = await core.sandbox.run(
        workspace.id,
        engagement.id,
        budget.id,
        backend=SandboxBackend.DOCKER,
        image_digest="python@sha256:" + "a" * 64,
        command=("python", "--version"),
        input_artifact_ids=(input_evidence.artifact.id,),
        secret_refs=(secret,),
        idempotency_key="sandbox-task-1",
    )
    prepared = await core.actions.prepare(
        workspace.id,
        engagement.id,
        submission.input.action,
        approval_expires_at=now + timedelta(minutes=5),
        actor="operator",
        correlation_id=uuid4(),
    )
    assert prepared.approval is not None and len(provider.tasks) == 0
    prepared = await core.actions.approve(
        workspace.id,
        engagement.id,
        prepared.execution.id,
        prepared.approval.id,
        prepared.execution.version,
        prepared.approval.version,
        actor="operator",
        correlation_id=uuid4(),
    )
    dispatch = await core.actions.mark_dispatched(
        workspace.id,
        engagement.id,
        prepared.execution.id,
        prepared.execution.version,
        budget.id,
        budget.version,
        submission.input.estimate,
        "sandbox-worker",
        actor="operator",
        correlation_id=uuid4(),
    )
    executed = await core.core_activities.execute_action(submission.input, 1)
    assert executed.outcome == ExecutorOutcome.SUCCEEDED, executed.reason
    repeated = await core.core_activities.execute_action(submission.input, 1)
    completed = await core.core_activities.complete_action(submission.input, dispatch, executed)

    assert completed.state == ExecutionState.SUCCEEDED
    assert repeated.observation_id == executed.observation_id
    assert len(provider.tasks) == 1
    assert provider.tasks[0].secret_refs == (secret,)
    assert provider.tasks[0].input_artifacts[0].sha256 == input_evidence.artifact.sha256
    duplicate = await core.sandbox.run(
        workspace.id,
        engagement.id,
        budget.id,
        backend=SandboxBackend.DOCKER,
        image_digest="python@sha256:" + "a" * 64,
        command=("python", "--version"),
        input_artifact_ids=(input_evidence.artifact.id,),
        secret_refs=(secret,),
        idempotency_key="sandbox-task-1",
    )
    assert duplicate.duplicate

    async with InMemoryUnitOfWork(core.state) as uow:
        observation = await uow.observations.get(workspace.id, executed.observation_id)
        assert observation is not None and len(observation.evidence_ids) == 3
        stdout = await uow.evidence.get(workspace.id, observation.evidence_ids[0])
        assert stdout is not None
        assert await core.artifacts.get(stdout.artifact) == b"sandbox stdout"
        event = next(item for item in core.state.events if item.event_type == "sandbox.completed")
        assert event.payload["task_hash"] == provider.tasks[0].fingerprint.value
        assert all(b"sandbox-secret" not in item.to_canonical_bytes() for item in core.state.events)
        await uow.commit()
