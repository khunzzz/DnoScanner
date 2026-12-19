from __future__ import annotations

from datetime import datetime

import pytest

from dnoscanner.application.errors import AggregateNotFound
from dnoscanner.application.observations import ObservationService
from dnoscanner.application.traffic import TrafficService
from dnoscanner.contracts.traffic import ReplayMode, TrafficExchange
from dnoscanner.domain.engagement import Origin
from dnoscanner.domain.ids import RequestTemplateId, TrafficExchangeId, new_id
from dnoscanner.infrastructure.persistence.memory import InMemoryState, InMemoryUnitOfWork


class FixedClock:
    def __init__(self, now: datetime) -> None:
        self.value = now

    def now(self) -> datetime:
        return self.value


@pytest.mark.asyncio
async def test_traffic_annotation_is_idempotent_scoped_and_creates_observation(now: datetime) -> None:
    state = InMemoryState()
    workspace_id = new_id()
    engagement_id = new_id()
    exchange = TrafficExchange(
        id=TrafficExchangeId(new_id()),
        engagement_id=engagement_id,
        action_id=None,
        request_template_id=RequestTemplateId(new_id()),
        origin=Origin.parse("https://example.com"),
        method="GET",
        path="/private",
        query_hash=None,
        role="user_a",
        session_id=None,
        session_version="anonymous",
        scope_version=1,
        replay_mode=ReplayMode.PROOF,
        status_code=200,
        evidence_ids=(),
        recorded_at=now,
    )
    clock = FixedClock(now)
    observations = ObservationService(lambda: InMemoryUnitOfWork(state), clock)
    service = TrafficService(lambda: InMemoryUnitOfWork(state), observations, clock)
    await service.record(workspace_id, exchange, actor="executor", correlation_id=new_id())

    annotation = await service.annotate(
        workspace_id,
        engagement_id,
        exchange.id,
        "Trusted note: recheck ownership",
        actor="operator",
        correlation_id=new_id(),
    )
    duplicate = await service.annotate(
        workspace_id,
        engagement_id,
        exchange.id,
        "Trusted note: recheck ownership",
        actor="operator",
        correlation_id=new_id(),
    )

    assert duplicate == annotation
    assert await service.annotations(workspace_id, engagement_id, exchange_id=exchange.id) == (annotation,)
    assert len(state.records["observation"]) == 1
    assert len([event for event in state.events if event.event_type == "traffic.annotated"]) == 1
    assert all(b"Trusted note: recheck ownership" not in event.to_canonical_bytes() for event in state.events)
    with pytest.raises(AggregateNotFound):
        await service.annotate(
            new_id(),
            engagement_id,
            exchange.id,
            "cross-tenant note",
            actor="operator",
            correlation_id=new_id(),
        )
