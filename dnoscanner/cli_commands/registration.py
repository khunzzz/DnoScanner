from __future__ import annotations

import asyncio
from uuid import UUID

import click

from dnoscanner.cli_support import _container, _emit, _ids, _state, _temporal_client
from dnoscanner.domain.ids import (
    BudgetId,
)
from dnoscanner.infrastructure.temporal.workflows import IntentWorkflow


def register(cli: click.Group) -> None:
    @cli.group()
    def register() -> None:
        pass

    @register.command("run")
    @click.argument("url")
    @click.option("--budget", "budget_id", type=UUID, required=True)
    @click.option("--role", required=True)
    @click.option("--timeout", type=click.FloatRange(1, 3600), default=300)
    @click.option("--wait", is_flag=True)
    @click.pass_context
    def register_run(ctx: click.Context, url: str, budget_id: UUID, role: str, timeout: float, wait: bool) -> None:
        state = _state(ctx)
        workspace_id, engagement_id = _ids(state)
        core = _container(state)

        async def execute() -> dict[str, object]:
            submission = await core.registration.create(
                workspace_id,
                engagement_id,
                BudgetId(budget_id),
                url,
                role=role,
                timeout_seconds=timeout,
            )
            client = await _temporal_client(state)
            handle = await client.start_workflow(
                IntentWorkflow.run,
                submission.input,
                id=submission.workflow_id,
                task_queue=state.settings.temporal.task_queue,
            )
            output: dict[str, object] = {
                "workflow_id": submission.workflow_id,
                "action_id": str(submission.input.action.id),
                "approval_required": True,
            }
            if wait:
                result = await handle.result()
                output["result"] = result.model_dump(mode="json")
            return output

        _emit(ctx, asyncio.run(execute()))
