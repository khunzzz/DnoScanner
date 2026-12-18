from __future__ import annotations

import hashlib
from pathlib import Path

import psycopg


class MigrationError(RuntimeError):
    pass


class PostgresMigrator:
    def __init__(self, dsn: str, migrations_path: Path | None = None) -> None:
        self._dsn = dsn
        self._path = migrations_path or Path(__file__).with_name("migrations")

    async def apply(self) -> tuple[str, ...]:
        applied: list[str] = []
        async with await psycopg.AsyncConnection.connect(self._dsn) as connection:
            for migration in sorted(self._path.glob("*.sql")):
                payload = migration.read_bytes()
                checksum = hashlib.sha256(payload).hexdigest()
                async with connection.transaction():
                    await connection.execute("SELECT pg_advisory_xact_lock(727272)")
                    await self._ensure_table(connection)
                    cursor = await connection.execute(
                        "SELECT checksum FROM schema_migrations WHERE name = %s",
                        (migration.name,),
                    )
                    row = await cursor.fetchone()
                    if row is not None:
                        if row[0] != checksum:
                            raise MigrationError(f"Applied migration changed: {migration.name}")
                        continue
                    await connection.execute(payload.decode("utf-8"))
                    await connection.execute(
                        "INSERT INTO schema_migrations (name, checksum) VALUES (%s, %s)",
                        (migration.name, checksum),
                    )
                    applied.append(migration.name)
        return tuple(applied)

    async def _ensure_table(self, connection: psycopg.AsyncConnection) -> None:
        await connection.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                name TEXT PRIMARY KEY,
                checksum TEXT NOT NULL,
                applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
