from __future__ import annotations

from typing import Any

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from dnoscanner.contracts.backup import SchemaMigrationVersion
from dnoscanner.domain.ids import WorkspaceId

TABLE_ORDER = (
    "domain_aggregates",
    "domain_graphs",
    "domain_events",
    "outbox",
    "inbox",
    "knowledge_documents",
    "request_gates",
    "request_gate_totals",
)
WORKSPACE_TABLES = {
    "domain_aggregates": sql.SQL("SELECT * FROM {} WHERE workspace_id = %s ORDER BY aggregate_type, aggregate_id"),
    "domain_graphs": sql.SQL("SELECT * FROM {} WHERE workspace_id = %s ORDER BY engagement_id, kind"),
    "domain_events": sql.SQL("SELECT * FROM {} WHERE workspace_id = %s ORDER BY sequence"),
    "knowledge_documents": sql.SQL("SELECT * FROM {} WHERE workspace_id = %s ORDER BY document_id"),
    "request_gates": sql.SQL("SELECT * FROM {} WHERE workspace_id = %s ORDER BY engagement_id, action_id"),
}


class PostgresBackupStore:
    def __init__(self, dsn: str) -> None:
        self._dsn = dsn

    async def export(self, workspace_id: WorkspaceId) -> dict[str, tuple[dict[str, object], ...]]:
        tables: dict[str, tuple[dict[str, object], ...]] = {}
        async with (
            await psycopg.AsyncConnection.connect(self._dsn, row_factory=dict_row) as connection,
            connection.transaction(),
        ):
            await connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            for table, statement in WORKSPACE_TABLES.items():
                cursor = await connection.execute(statement.format(sql.Identifier(table)), (workspace_id,))
                tables[table] = tuple(dict(row) for row in await cursor.fetchall())
            tables["outbox"] = await self._rows(
                connection,
                """
                SELECT o.* FROM outbox AS o
                JOIN domain_events AS e ON e.event_id = o.event_id
                WHERE e.workspace_id = %s ORDER BY e.sequence
                """,
                workspace_id,
            )
            tables["inbox"] = await self._rows(
                connection,
                """
                SELECT i.* FROM inbox AS i
                JOIN domain_events AS e ON e.event_id = i.event_id
                WHERE e.workspace_id = %s ORDER BY e.sequence
                """,
                workspace_id,
            )
            tables["request_gate_totals"] = await self._rows(
                connection,
                """
                SELECT g.* FROM request_gate_totals AS g
                JOIN domain_aggregates AS e ON e.aggregate_id = g.engagement_id
                WHERE e.workspace_id = %s AND e.aggregate_type = 'engagement'
                ORDER BY g.engagement_id, g.origin
                """,
                workspace_id,
            )
        return tables

    async def restore(self, workspace_id: WorkspaceId, tables: dict[str, tuple[dict[str, object], ...]]) -> None:
        if set(tables) - set(TABLE_ORDER):
            raise ValueError("Backup contains unknown tables")
        async with await psycopg.AsyncConnection.connect(self._dsn) as connection, connection.transaction():
            await connection.execute("SELECT pg_advisory_xact_lock(727273)")
            cursor = await connection.execute(
                "SELECT COUNT(*) FROM domain_aggregates WHERE workspace_id = %s", (workspace_id,)
            )
            count = await cursor.fetchone()
            if count != (0,):
                raise ValueError("Restore target workspace is not empty")
            for table in TABLE_ORDER:
                rows = tables.get(table, ())
                for row in rows:
                    await self._insert(connection, table, row)
            await connection.execute(
                """
                    SELECT setval(
                        pg_get_serial_sequence('domain_events', 'sequence'),
                        GREATEST(
                            (SELECT last_value FROM domain_events_sequence_seq),
                            COALESCE((SELECT MAX(sequence) FROM domain_events), 1)
                        ),
                        true
                    )
                    """
            )

    async def schema_versions(self) -> tuple[SchemaMigrationVersion, ...]:
        async with await psycopg.AsyncConnection.connect(self._dsn) as connection:
            cursor = await connection.execute("SELECT name, checksum FROM schema_migrations ORDER BY name")
            rows = await cursor.fetchall()
        return tuple(SchemaMigrationVersion(name=row[0], checksum=row[1]) for row in rows)

    @staticmethod
    async def _rows(
        connection: psycopg.AsyncConnection[Any],
        query: str,
        workspace_id: WorkspaceId,
    ) -> tuple[dict[str, object], ...]:
        cursor = await connection.execute(query, (workspace_id,))
        return tuple(dict(row) for row in await cursor.fetchall())

    @staticmethod
    async def _insert(
        connection: psycopg.AsyncConnection,
        table: str,
        row: dict[str, object],
    ) -> None:
        if not row:
            raise ValueError("Backup row must contain columns")
        columns = tuple(row)
        values = [Jsonb(value) if column == "payload" else value for column, value in row.items()]
        query = sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
            sql.Identifier(table),
            sql.SQL(", ").join(map(sql.Identifier, columns)),
            sql.SQL(", ").join(sql.Placeholder() for _ in columns),
        )
        await connection.execute(query, values)
