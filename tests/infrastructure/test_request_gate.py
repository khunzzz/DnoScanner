from __future__ import annotations

import asyncio

import pytest

from dnoscanner.domain.engagement import Origin
from dnoscanner.domain.ids import ActionId, EngagementId, WorkspaceId, new_id
from dnoscanner.domain.noise import NoiseLimit
from dnoscanner.infrastructure.rate_limits.memory import InMemoryRequestGate, RequestLimitExceeded


@pytest.mark.asyncio
async def test_request_gate_enforces_total_limit() -> None:
    gate = InMemoryRequestGate()
    workspace_id = WorkspaceId(new_id())
    engagement_id = EngagementId(new_id())
    origin = Origin.parse("https://example.com")
    limit = NoiseLimit(requests_per_second=100, max_requests=2, max_concurrency=2)

    for _ in range(2):
        async with gate.acquire(workspace_id, engagement_id, ActionId(new_id()), origin, limit):
            pass
    with pytest.raises(RequestLimitExceeded):
        async with gate.acquire(workspace_id, engagement_id, ActionId(new_id()), origin, limit):
            pass


@pytest.mark.asyncio
async def test_request_gate_enforces_concurrency() -> None:
    gate = InMemoryRequestGate()
    workspace_id = WorkspaceId(new_id())
    engagement_id = EngagementId(new_id())
    origin = Origin.parse("https://example.com")
    limit = NoiseLimit(requests_per_second=100, max_requests=10, max_concurrency=1)
    active = 0
    maximum = 0

    async def run() -> None:
        nonlocal active, maximum
        async with gate.acquire(workspace_id, engagement_id, ActionId(new_id()), origin, limit):
            active += 1
            maximum = max(maximum, active)
            await asyncio.sleep(0.01)
            active -= 1

    await asyncio.gather(*(run() for _ in range(3)))
    assert maximum == 1
