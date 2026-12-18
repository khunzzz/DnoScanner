from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from dnoscanner.domain.engagement import Origin
from dnoscanner.domain.ids import ActionId, EngagementId, WorkspaceId
from dnoscanner.domain.noise import NoiseLimit


class RequestLimitExceeded(RuntimeError):
    pass


@dataclass
class _OriginState:
    count: int = 0
    available_at: float = 0.0
    semaphore: asyncio.Semaphore | None = None


class InMemoryRequestGate:
    def __init__(self) -> None:
        self._states: dict[tuple[EngagementId, str], _OriginState] = {}
        self._locks: dict[tuple[EngagementId, str], asyncio.Lock] = {}
        self._guard = asyncio.Lock()

    @asynccontextmanager
    async def acquire(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        action_id: ActionId,
        origin: Origin,
        limit: NoiseLimit,
    ) -> AsyncIterator[None]:
        key = (engagement_id, origin.key)
        lock = await self._lock(key)
        async with lock:
            state = self._states.setdefault(key, _OriginState())
            if state.count >= limit.max_requests:
                raise RequestLimitExceeded(f"Request limit exceeded for {origin.key}")
            state.count += 1
            now = time.monotonic()
            start = max(now, state.available_at)
            state.available_at = start + 1 / limit.requests_per_second
            if state.semaphore is None:
                state.semaphore = asyncio.Semaphore(limit.max_concurrency)
            semaphore = state.semaphore
        delay = max(0.0, start - time.monotonic())
        if delay:
            await asyncio.sleep(delay)
        await semaphore.acquire()
        try:
            yield
        finally:
            semaphore.release()

    async def backoff(
        self,
        engagement_id: EngagementId,
        origin: Origin,
        status_code: int,
        limit: NoiseLimit,
    ) -> None:
        if status_code not in {429, 503}:
            return
        key = (engagement_id, origin.key)
        async with await self._lock(key):
            state = self._states.setdefault(key, _OriginState())
            state.available_at = max(state.available_at, time.monotonic() + limit.backoff_seconds)

    async def _lock(self, key: tuple[EngagementId, str]) -> asyncio.Lock:
        async with self._guard:
            return self._locks.setdefault(key, asyncio.Lock())
