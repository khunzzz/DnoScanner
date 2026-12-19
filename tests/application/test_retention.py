from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pytest

from dnoscanner.application.evidence import EvidenceService
from dnoscanner.application.retention import RetentionService
from dnoscanner.contracts.lifecycle import RetentionRule
from dnoscanner.domain.evidence import EvidenceRole
from dnoscanner.domain.ids import EngagementId, WorkspaceId, new_id
from dnoscanner.domain.lifecycle import CleanupState
from dnoscanner.infrastructure.artifacts.local import ArtifactIntegrityError, LocalArtifactStore
from dnoscanner.infrastructure.persistence.memory import InMemoryState, InMemoryUnitOfWork


class FixedClock:
    def __init__(self, now: datetime) -> None:
        self.value = now

    def now(self) -> datetime:
        return self.value


class DeleteThenFailStore:
    def __init__(self, delegate: LocalArtifactStore) -> None:
        self.delegate = delegate

    async def put(self, *args, **kwargs):
        return await self.delegate.put(*args, **kwargs)

    async def get(self, artifact):
        return await self.delegate.get(artifact)

    async def delete(self, artifact) -> None:
        await self.delegate.delete(artifact)
        raise OSError("simulated crash with secret=do-not-expose")


async def capture(
    state: InMemoryState,
    artifacts: LocalArtifactStore,
    workspace_id: WorkspaceId,
    engagement_id: EngagementId,
    now: datetime,
    payload: bytes,
    evidence_role: EvidenceRole = EvidenceRole.CONTEXT,
):
    return await EvidenceService(lambda: InMemoryUnitOfWork(state), artifacts, FixedClock(now)).capture(
        workspace_id,
        engagement_id,
        payload,
        "text/plain",
        "trace",
        evidence_role,
        "test",
        source_action_id=None,
        asset_ids=(),
        scope_version=1,
        target_build="build-1",
        session_version="1",
        actor="operator",
        correlation_id=new_id(),
    )


@pytest.mark.asyncio
async def test_retention_deletes_expired_context_and_protects_proof(now: datetime, tmp_path: Path) -> None:
    state = InMemoryState()
    artifacts = LocalArtifactStore(tmp_path)
    workspace_id = WorkspaceId(new_id())
    engagement_id = EngagementId(new_id())
    old = now - timedelta(hours=2)
    context = await capture(state, artifacts, workspace_id, engagement_id, old, b"old trace")
    proof = await capture(state, artifacts, workspace_id, engagement_id, old, b"proof", EvidenceRole.PROOF)
    service = RetentionService(lambda: InMemoryUnitOfWork(state), artifacts, FixedClock(now))

    result = await service.apply(
        workspace_id,
        engagement_id,
        (RetentionRule(artifact_role="trace", retention_seconds=60),),
        actor="operator",
        correlation_id=new_id(),
    )
    repeated = await service.apply(
        workspace_id,
        engagement_id,
        (RetentionRule(artifact_role="trace", retention_seconds=60),),
        actor="operator",
        correlation_id=new_id(),
    )

    assert (result.deleted, result.retained, result.failed) == (1, 1, 0)
    assert repeated.deleted == 0
    with pytest.raises(ArtifactIntegrityError):
        await artifacts.get(context.artifact)
    assert await artifacts.get(proof.artifact) == b"proof"
    async with InMemoryUnitOfWork(state) as uow:
        cleanups = await uow.cleanups.list(workspace_id, engagement_id)
        assert len(cleanups) == 1 and cleanups[0].state is CleanupState.DELETED
        assert await uow.evidence.get(workspace_id, context.id) == context
        await uow.commit()


@pytest.mark.asyncio
async def test_retention_never_unlinks_shared_content(now: datetime, tmp_path: Path) -> None:
    state = InMemoryState()
    artifacts = LocalArtifactStore(tmp_path)
    workspace_id = WorkspaceId(new_id())
    engagement_id = EngagementId(new_id())
    old = now - timedelta(hours=2)
    first = await capture(state, artifacts, workspace_id, engagement_id, old, b"shared")
    await capture(state, artifacts, workspace_id, engagement_id, old, b"shared")

    result = await RetentionService(lambda: InMemoryUnitOfWork(state), artifacts, FixedClock(now)).apply(
        workspace_id,
        engagement_id,
        (RetentionRule(artifact_role="trace", retention_seconds=60),),
        actor="operator",
        correlation_id=new_id(),
    )

    assert result.shared == 2 and result.deleted == 0
    assert await artifacts.get(first.artifact) == b"shared"
    assert state.records["cleanup"] == {}


@pytest.mark.asyncio
async def test_retention_reconciles_delete_crash_without_leaking_error(now: datetime, tmp_path: Path) -> None:
    state = InMemoryState()
    artifacts = LocalArtifactStore(tmp_path)
    workspace_id = WorkspaceId(new_id())
    engagement_id = EngagementId(new_id())
    await capture(state, artifacts, workspace_id, engagement_id, now - timedelta(hours=2), b"trace")

    def factory() -> InMemoryUnitOfWork:
        return InMemoryUnitOfWork(state)

    failing = RetentionService(factory, DeleteThenFailStore(artifacts), FixedClock(now))

    failed = await failing.apply(
        workspace_id,
        engagement_id,
        (RetentionRule(artifact_role="trace", retention_seconds=60),),
        actor="operator",
        correlation_id=new_id(),
    )
    recovered = await RetentionService(factory, artifacts, FixedClock(now)).apply(
        workspace_id,
        engagement_id,
        (RetentionRule(artifact_role="trace", retention_seconds=60),),
        actor="operator",
        correlation_id=new_id(),
    )

    assert failed.failed == 1 and recovered.deleted == 1
    assert all(b"do-not-expose" not in event.to_canonical_bytes() for event in state.events)
    cleanup = next(iter(state.records["cleanup"].values())).value
    assert cleanup.state is CleanupState.DELETED and cleanup.failure is None
