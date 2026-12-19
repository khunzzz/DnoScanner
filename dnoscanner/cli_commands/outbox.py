from __future__ import annotations

import asyncio
from uuid import UUID

import click

from dnoscanner.cli_support import _emit, _state
from dnoscanner.infrastructure.postgres.outbox import PostgresOutboxAdmin


def register(cli: click.Group) -> None:
    @cli.group()
    def outbox() -> None:
        pass

    @outbox.command("dead")
    @click.option("--limit", type=click.IntRange(1, 1000), default=100)
    @click.pass_context
    def outbox_dead(ctx: click.Context, limit: int) -> None:
        state = _state(ctx)
        admin = PostgresOutboxAdmin(state.settings.database.dsn.get_secret_value())
        result = asyncio.run(admin.list_dead_letters(limit=limit))
        _emit(ctx, result)

    @outbox.command("retry")
    @click.argument("event_id", type=UUID)
    @click.pass_context
    def outbox_retry(ctx: click.Context, event_id: UUID) -> None:
        state = _state(ctx)
        admin = PostgresOutboxAdmin(state.settings.database.dsn.get_secret_value())
        updated = asyncio.run(admin.retry(event_id))
        if not updated:
            raise RuntimeError("Dead-letter event was not found")
        _emit(ctx, {"event_id": event_id, "retry": True})
