from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID, uuid4

import psycopg
from psycopg_pool import AsyncConnectionPool

from dnoscanner.contracts.events import DeadLetter, EventEnvelope
from dnoscanner.domain.common import utc_now
from dnoscanner.ports.events import EventPublisher

from .pool import PostgresConnectionSource


@dataclass(frozen=True, slots=True)
class OutboxBatch:
    token: UUID
    events: tuple[EventEnvelope, ...]


class PostgresOutboxRelay:
    def __init__(
        self,
        dsn: str,
        publisher: EventPublisher,
        *,
        max_attempts: int = 10,
        pool: AsyncConnectionPool | None = None,
    ) -> None:
        if max_attempts < 1:
            raise ValueError("max_attempts must be positive")
        self._connections = PostgresConnectionSource(dsn, pool)
        self._publisher = publisher
        self._max_attempts = max_attempts

    async def run_once(self, batch_size: int = 20) -> int:
        if not 1 <= batch_size <= 1000:
            raise ValueError("batch_size must be between 1 and 1000")
        batch = await self._claim(batch_size)
        published = 0
        for event in batch.events:
            try:
                await self._publisher.publish(event)
            except Exception as exc:
                await self._fail(batch.token, event.event_id, type(exc).__name__)
            else:
                if await self._publish(batch.token, event.event_id):
                    published += 1
        return published

    async def _claim(self, batch_size: int) -> OutboxBatch:
        token = uuid4()
        expires_at = utc_now() + timedelta(minutes=1)
        async with self._connections.connect() as connection:
            cursor = await connection.execute(
                """
                SELECT e.payload
                FROM outbox AS o
                JOIN domain_events AS e ON e.event_id = o.event_id
                WHERE o.published_at IS NULL
                  AND o.dead_lettered_at IS NULL
                  AND o.available_at <= NOW()
                  AND (o.claim_expires_at IS NULL OR o.claim_expires_at <= NOW())
                ORDER BY e.sequence
                FOR UPDATE OF o SKIP LOCKED
                LIMIT %s
                """,
                (batch_size,),
            )
            rows = await cursor.fetchall()
            if not rows:
                return OutboxBatch(token, ())
            event_ids = [EventEnvelope.from_json_value(row[0]).event_id for row in rows]
            await connection.execute(
                """
                UPDATE outbox
                SET claim_token = %s, claim_expires_at = %s
                WHERE event_id = ANY(%s)
                """,
                (token, expires_at, event_ids),
            )
        return OutboxBatch(token, tuple(EventEnvelope.from_json_value(row[0]) for row in rows))

    async def _publish(self, token: UUID, event_id: UUID) -> bool:
        async with self._connections.connect() as connection:
            cursor = await connection.execute(
                """
                UPDATE outbox
                SET published_at = NOW(), claim_token = NULL, claim_expires_at = NULL, last_error = NULL
                WHERE event_id = %s AND claim_token = %s
                """,
                (event_id, token),
            )
            return cursor.rowcount == 1

    async def _fail(self, token: UUID, event_id: UUID, error: str) -> None:
        async with self._connections.connect() as connection:
            cursor = await connection.execute(
                "SELECT attempts FROM outbox WHERE event_id = %s AND claim_token = %s FOR UPDATE",
                (event_id, token),
            )
            row = await cursor.fetchone()
            if row is None:
                return
            attempts = row[0] + 1
            retry_at = utc_now() + timedelta(seconds=min(300, 2 ** min(attempts, 8)))
            await connection.execute(
                """
                UPDATE outbox
                SET attempts = %s,
                    available_at = %s,
                    dead_lettered_at = CASE WHEN %s >= %s THEN NOW() ELSE NULL END,
                    claim_token = NULL,
                    claim_expires_at = NULL,
                    last_error = %s
                WHERE event_id = %s AND claim_token = %s
                """,
                (attempts, retry_at, attempts, self._max_attempts, error, event_id, token),
            )


class PostgresOutboxAdmin:
    def __init__(self, dsn: str, *, pool: AsyncConnectionPool | None = None) -> None:
        self._connections = PostgresConnectionSource(dsn, pool)

    async def list_dead_letters(self, *, limit: int = 100) -> tuple[DeadLetter, ...]:
        if not 1 <= limit <= 1000:
            raise ValueError("Dead-letter limit must be between 1 and 1000")
        async with self._connections.connect() as connection:
            cursor = await connection.execute(
                """
                SELECT e.payload, o.attempts, o.dead_lettered_at, o.last_error
                FROM outbox AS o
                JOIN domain_events AS e ON e.event_id = o.event_id
                WHERE o.dead_lettered_at IS NOT NULL
                ORDER BY e.sequence LIMIT %s
                """,
                (limit,),
            )
            rows = await cursor.fetchall()
        return tuple(
            DeadLetter(
                event=EventEnvelope.from_json_value(row[0]),
                attempts=row[1],
                dead_lettered_at=row[2],
                last_error=row[3],
            )
            for row in rows
        )

    async def retry(self, event_id: UUID) -> bool:
        async with self._connections.connect() as connection:
            cursor = await connection.execute(
                """
                UPDATE outbox
                SET available_at = NOW(), attempts = 0, dead_lettered_at = NULL,
                    claim_token = NULL, claim_expires_at = NULL, last_error = NULL
                WHERE event_id = %s AND dead_lettered_at IS NOT NULL AND published_at IS NULL
                """,
                (event_id,),
            )
        return cursor.rowcount == 1


class PostgresInbox:
    def __init__(self, connection: psycopg.AsyncConnection) -> None:
        self._connection = connection

    async def try_record(self, consumer: str, event_id: UUID) -> bool:
        cursor = await self._connection.execute(
            """
            INSERT INTO inbox (consumer, event_id) VALUES (%s, %s)
            ON CONFLICT DO NOTHING
            """,
            (consumer, event_id),
        )
        return cursor.rowcount == 1
