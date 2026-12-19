from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import psycopg
from psycopg_pool import AsyncConnectionPool


class PostgresConnectionSource:
    def __init__(self, dsn: str, pool: AsyncConnectionPool | None = None) -> None:
        self._dsn = dsn
        self._pool = pool
        self._opened = False
        self._open_lock = asyncio.Lock()

    @asynccontextmanager
    async def connect(self) -> AsyncIterator[psycopg.AsyncConnection]:
        if self._pool is None:
            async with await psycopg.AsyncConnection.connect(self._dsn) as connection:
                yield connection
            return
        if not self._opened:
            async with self._open_lock:
                if not self._opened:
                    await self._pool.open()
                    self._opened = True
        async with self._pool.connection() as connection:
            yield connection


def create_postgres_pool(dsn: str, *, max_size: int = 10) -> AsyncConnectionPool:
    if not 1 <= max_size <= 100:
        raise ValueError("PostgreSQL pool size must be between 1 and 100")
    return AsyncConnectionPool(
        dsn,
        min_size=1,
        max_size=max_size,
        timeout=10,
        open=False,
    )
