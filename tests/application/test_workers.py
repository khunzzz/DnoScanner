from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from dnoscanner.application.errors import AggregateNotFound
from dnoscanner.application.workers import WorkerRegistry
from dnoscanner.domain.engagement import Workspace
from dnoscanner.domain.ids import new_id
from dnoscanner.infrastructure.persistence.memory import InMemoryState, InMemoryUnitOfWork


class FixedClock:
    def __init__(self, value: datetime) -> None:
        self.value = value

    def now(self) -> datetime:
        return self.value


@pytest.mark.asyncio
async def test_worker_enrollment_heartbeat_drain_and_capability_routing() -> None:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    clock = FixedClock(now)
    state = InMemoryState()
    workspace = Workspace.create("client")
    other = Workspace.create("other")
    async with InMemoryUnitOfWork(state) as uow:
        await uow.workspaces.add(workspace.id, workspace)
        await uow.workspaces.add(other.id, other)
        await uow.commit()
    registry = WorkerRegistry(lambda: InMemoryUnitOfWork(state), clock)
    first = await registry.enroll(
        "worker-1",
        (workspace.id,),
        ("browser", "sandbox"),
        actor="admin",
        correlation_id=uuid4(),
    )
    clock.value = now + timedelta(seconds=1)
    second = await registry.enroll(
        "worker-2",
        (workspace.id,),
        ("browser",),
        actor="admin",
        correlation_id=uuid4(),
    )

    assert await registry.route(workspace.id, "browser") == "dnoscanner-browser"
    assert await registry.route(other.id, "browser") is None
    clock.value = now + timedelta(seconds=2)
    first = await registry.heartbeat(
        workspace.id,
        first.id,
        first.version,
        actor="worker-1",
        correlation_id=uuid4(),
    )
    assert first.last_heartbeat == now + timedelta(seconds=2)
    first = await registry.drain(
        workspace.id,
        first.id,
        first.version,
        actor="operator",
        correlation_id=uuid4(),
    )
    assert first.status.value == "draining"
    assert second.status.value == "online"

    clock.value = now + timedelta(seconds=10)
    expired = await registry.expire_offline(
        workspace.id,
        second.id,
        5,
        actor="system",
        correlation_id=uuid4(),
    )
    assert expired.status.value == "offline"
    assert await registry.route(workspace.id, "sandbox") is None

    with pytest.raises(AggregateNotFound):
        await registry.enroll("bad", (new_id(),), ("browser",), actor="admin", correlation_id=uuid4())
