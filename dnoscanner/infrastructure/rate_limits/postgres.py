from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

from psycopg_pool import AsyncConnectionPool

from dnoscanner.domain.engagement import Origin
from dnoscanner.domain.ids import ActionId, EngagementId, WorkspaceId
from dnoscanner.domain.noise import NoiseLimit
from dnoscanner.infrastructure.postgres.pool import PostgresConnectionSource

from .memory import RequestLimitExceeded


class PostgresRequestGate:
    def __init__(self, dsn: str, *, pool: AsyncConnectionPool | None = None) -> None:
        self._connections = PostgresConnectionSource(dsn, pool)

    @asynccontextmanager
    async def acquire(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        action_id: ActionId,
        origin: Origin,
        limit: NoiseLimit,
    ) -> AsyncIterator[None]:
        while True:
            reserved, delay = await self._reserve(workspace_id, engagement_id, action_id, origin, limit)
            if reserved:
                break
            await asyncio.sleep(delay)
        try:
            if delay:
                await asyncio.sleep(delay)
            yield
        finally:
            await self._release(engagement_id, action_id)

    async def backoff(
        self,
        engagement_id: EngagementId,
        origin: Origin,
        status_code: int,
        limit: NoiseLimit,
    ) -> None:
        if status_code not in {429, 503}:
            return
        async with self._connections.connect() as connection:
            await connection.execute(
                """
                UPDATE request_gate_totals
                SET available_at = GREATEST(available_at, NOW() + %s * INTERVAL '1 second')
                WHERE engagement_id = %s AND origin = %s
                """,
                (limit.backoff_seconds, engagement_id, origin.key),
            )

    async def _reserve(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        action_id: ActionId,
        origin: Origin,
        limit: NoiseLimit,
    ) -> tuple[bool, float]:
        now = datetime.now(UTC)
        async with self._connections.connect() as connection:
            await connection.execute("DELETE FROM request_gates WHERE expires_at <= %s", (now,))
            cursor = await connection.execute(
                "SELECT expires_at FROM request_gates WHERE engagement_id = %s AND action_id = %s",
                (engagement_id, action_id),
            )
            if await cursor.fetchone() is not None:
                return True, 0.0
            await connection.execute(
                """
                INSERT INTO request_gate_totals (engagement_id, origin, request_count, available_at)
                VALUES (%s, %s, 0, %s) ON CONFLICT DO NOTHING
                """,
                (engagement_id, origin.key, now),
            )
            cursor = await connection.execute(
                """
                SELECT request_count, available_at FROM request_gate_totals
                WHERE engagement_id = %s AND origin = %s FOR UPDATE
                """,
                (engagement_id, origin.key),
            )
            total = await cursor.fetchone()
            if total is None:
                raise RuntimeError("Request gate total is missing after initialization")
            cursor = await connection.execute(
                """
                SELECT COUNT(*), MIN(expires_at) FROM request_gates
                WHERE engagement_id = %s AND origin = %s
                """,
                (engagement_id, origin.key),
            )
            active = await cursor.fetchone()
            if active is None:
                raise RuntimeError("Request gate aggregate query returned no row")
            if active[0] >= limit.max_concurrency:
                wait = max(0.01, (active[1] - now).total_seconds())
                return False, wait
            if total[0] >= limit.max_requests:
                raise RequestLimitExceeded(f"Request limit exceeded for {origin.key}")
            start = max(now, total[1])
            await connection.execute(
                """
                UPDATE request_gate_totals
                SET request_count = request_count + 1, available_at = %s
                WHERE engagement_id = %s AND origin = %s
                """,
                (start + timedelta(seconds=1 / limit.requests_per_second), engagement_id, origin.key),
            )
            await connection.execute(
                """
                INSERT INTO request_gates (
                    workspace_id, engagement_id, origin, action_id, request_count, available_at, expires_at
                ) VALUES (%s, %s, %s, %s, 1, %s, %s)
                """,
                (
                    workspace_id,
                    engagement_id,
                    origin.key,
                    action_id,
                    start,
                    start + timedelta(seconds=limit.timeout_seconds),
                ),
            )
        return True, max(0.0, (start - now).total_seconds())

    async def _release(self, engagement_id: EngagementId, action_id: ActionId) -> None:
        async with self._connections.connect() as connection:
            await connection.execute(
                "DELETE FROM request_gates WHERE engagement_id = %s AND action_id = %s",
                (engagement_id, action_id),
            )
