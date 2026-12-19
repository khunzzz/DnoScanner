from __future__ import annotations

import asyncio
from uuid import uuid4

import click

from dnoscanner.application.planning import PlanningSignals
from dnoscanner.cli_support import _container, _emit, _ids, _state
from dnoscanner.domain.budget import Usage


def register(cli: click.Group) -> None:
    @cli.group()
    def plan() -> None:
        pass

    @plan.command("round")
    @click.option("--shadow", is_flag=True)
    @click.option("--force", is_flag=True)
    @click.pass_context
    def plan_round(ctx: click.Context, shadow: bool, force: bool) -> None:
        state = _state(ctx)
        workspace_id, engagement_id = _ids(state)
        core = _container(state, shadow=shadow)
        result = asyncio.run(
            core.planning.run_round(
                workspace_id,
                engagement_id,
                signals=PlanningSignals(force=force),
                actor="operator" if not shadow else "shadow-planner",
                correlation_id=uuid4(),
            )
        )
        _emit(ctx, result)

    @cli.group()
    def budget() -> None:
        pass

    @budget.command("create")
    @click.option("--requests", type=click.IntRange(1, 100_000), default=120)
    @click.pass_context
    def budget_create(ctx: click.Context, requests: int) -> None:
        state = _state(ctx)
        workspace_id, engagement_id = _ids(state)
        core = _container(state)
        result = asyncio.run(
            core.actions.create_budget(
                workspace_id,
                engagement_id,
                Usage(requests=requests),
                actor="operator",
                correlation_id=uuid4(),
            )
        )
        _emit(ctx, result, summary=str(result.id))
