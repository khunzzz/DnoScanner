from __future__ import annotations

from datetime import datetime
from uuid import uuid4

import pytest

from dnoscanner.application.errors import OptimisticConcurrencyError
from dnoscanner.contracts.events import EventEnvelope
from dnoscanner.domain.engagement import Engagement, Goal, Scope, Workspace
from dnoscanner.domain.ids import WorkspaceId
from dnoscanner.infrastructure.persistence.memory import InMemoryState, InMemoryUnitOfWork


def event_for(workspace: Workspace, engagement: Engagement, now: datetime) -> EventEnvelope:
    return EventEnvelope.create(
        event_type="engagement.created",
        schema_version=1,
        occurred_at=now,
        workspace_id=workspace.id,
        engagement_id=engagement.id,
        aggregate_type="engagement",
        aggregate_id=engagement.id,
        aggregate_version=engagement.version,
        actor="test",
        correlation_id=uuid4(),
    )


@pytest.mark.asyncio
async def test_uow_commit_persists_aggregate_event_and_outbox(scope: Scope, now: datetime) -> None:
    state = InMemoryState()
    workspace = Workspace.create("client")
    engagement = Engagement.create(workspace.id, "shop", scope, created_at=now)
    event = event_for(workspace, engagement, now)

    async with InMemoryUnitOfWork(state) as uow:
        await uow.workspaces.add(workspace.id, workspace)
        await uow.engagements.add(workspace.id, engagement)
        await uow.events.append(workspace.id, event)
        await uow.commit()

    async with InMemoryUnitOfWork(state) as uow:
        assert await uow.engagements.get(workspace.id, engagement.id) == engagement
        assert await uow.events.list(workspace.id) == (event,)
        await uow.commit()
    assert state.outbox_pending == [event.event_id]


@pytest.mark.asyncio
async def test_uow_rollback_removes_aggregate_event_and_outbox(scope: Scope, now: datetime) -> None:
    state = InMemoryState()
    workspace = Workspace.create("client")
    engagement = Engagement.create(workspace.id, "shop", scope, created_at=now)

    with pytest.raises(RuntimeError, match="failure"):
        async with InMemoryUnitOfWork(state) as uow:
            await uow.workspaces.add(workspace.id, workspace)
            await uow.engagements.add(workspace.id, engagement)
            await uow.events.append(workspace.id, event_for(workspace, engagement, now))
            raise RuntimeError("failure")

    async with InMemoryUnitOfWork(state) as uow:
        assert await uow.engagements.get(workspace.id, engagement.id) is None
        assert await uow.events.list(workspace.id) == ()
        await uow.commit()
    assert state.outbox_pending == []


@pytest.mark.asyncio
async def test_stale_aggregate_update_is_rejected(scope: Scope, now: datetime) -> None:
    state = InMemoryState()
    engagement = Engagement.create(WorkspaceId(uuid4()), "shop", scope, created_at=now)
    engagement = engagement.with_goals((Goal.create("Goal", "Proof"),), now)
    async with InMemoryUnitOfWork(state) as uow:
        await uow.engagements.add(engagement.workspace_id, engagement)
        await uow.commit()

    async with InMemoryUnitOfWork(state) as uow:
        current = await uow.engagements.get(engagement.workspace_id, engagement.id)
        assert current is not None
        await uow.engagements.save(engagement.workspace_id, current.mark_ready(now), 2)
        await uow.commit()

    with pytest.raises(OptimisticConcurrencyError):
        async with InMemoryUnitOfWork(state) as uow:
            await uow.engagements.save(engagement.workspace_id, engagement.mark_ready(now), 2)
            await uow.commit()


@pytest.mark.asyncio
async def test_repository_enforces_workspace_isolation(scope: Scope, now: datetime) -> None:
    state = InMemoryState()
    engagement = Engagement.create(WorkspaceId(uuid4()), "shop", scope, created_at=now)
    async with InMemoryUnitOfWork(state) as uow:
        await uow.engagements.add(engagement.workspace_id, engagement)
        await uow.commit()

    async with InMemoryUnitOfWork(state) as uow:
        assert await uow.engagements.get(WorkspaceId(uuid4()), engagement.id) is None
        await uow.commit()
