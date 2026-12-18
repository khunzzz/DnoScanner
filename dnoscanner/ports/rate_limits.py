from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Protocol

from dnoscanner.domain.engagement import Origin
from dnoscanner.domain.ids import ActionId, EngagementId, WorkspaceId
from dnoscanner.domain.noise import NoiseLimit


class RequestGate(Protocol):
    @asynccontextmanager
    def acquire(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        action_id: ActionId,
        origin: Origin,
        limit: NoiseLimit,
    ) -> AsyncIterator[None]: ...

    async def backoff(
        self,
        engagement_id: EngagementId,
        origin: Origin,
        status_code: int,
        limit: NoiseLimit,
    ) -> None: ...


class Sleeper(Protocol):
    def __call__(self, delay: float) -> Awaitable[None]: ...


GateFactory = Callable[[], RequestGate]
