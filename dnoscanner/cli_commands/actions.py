from __future__ import annotations

import asyncio
from uuid import UUID

import click

from dnoscanner.cli_support import _emit, _state, _temporal_client
from dnoscanner.infrastructure.temporal.workflows import IntentWorkflow


def register(cli: click.Group) -> None:
    @cli.group()
    def action() -> None:
        pass

    @action.command("approve")
    @click.argument("action_id", type=UUID)
    @click.pass_context
    def action_approve(ctx: click.Context, action_id: UUID) -> None:
        asyncio.run(_action_decision(ctx, action_id, approve=True))

    @action.command("deny")
    @click.argument("action_id", type=UUID)
    @click.pass_context
    def action_deny(ctx: click.Context, action_id: UUID) -> None:
        asyncio.run(_action_decision(ctx, action_id, approve=False))

    async def _action_decision(ctx: click.Context, action_id: UUID, *, approve: bool) -> None:
        state = _state(ctx)
        client = await _temporal_client(state)
        handle = client.get_workflow_handle(f"intent-{action_id}")
        if approve:
            result = await handle.execute_update(IntentWorkflow.approve, "operator")
        else:
            result = await handle.execute_update(IntentWorkflow.deny, "operator")
        _emit(ctx, result, summary=result.detail)
