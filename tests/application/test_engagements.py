from __future__ import annotations

from datetime import datetime
from uuid import uuid4

import pytest

from dnoscanner.application.engagements import EngagementService
from dnoscanner.domain.engagement import EngagementState, Goal, Scope
from dnoscanner.infrastructure.persistence.memory import InMemoryState, InMemoryUnitOfWork


class FixedClock:
    def __init__(self, value: datetime) -> None:
        self._value = value

    def now(self) -> datetime:
        return self._value


@pytest.mark.asyncio
async def test_engagement_service_emits_versioned_events(scope: Scope, now: datetime) -> None:
    state = InMemoryState()
    service = EngagementService(lambda: InMemoryUnitOfWork(state), FixedClock(now))

    workspace = await service.create_workspace("client", actor="operator", correlation_id=uuid4())
    engagement = await service.create_engagement(
        workspace.id,
        "shop",
        scope,
        (Goal.create("Access control", "Cross-role proof"),),
        actor="operator",
        correlation_id=uuid4(),
    )
    engagement = await service.mark_ready(
        workspace.id,
        engagement.id,
        engagement.version,
        actor="operator",
        correlation_id=uuid4(),
    )
    engagement = await service.start(
        workspace.id,
        engagement.id,
        engagement.version,
        actor="operator",
        correlation_id=uuid4(),
    )

    assert engagement.state == EngagementState.RUNNING
    assert engagement.version == 4
    assert len(state.events) == 4
    assert [event.event_type for event in state.events] == [
        "workspace.created",
        "engagement.created",
        "engagement.readied",
        "engagement.started",
    ]
    assert len(state.outbox_pending) == 4
