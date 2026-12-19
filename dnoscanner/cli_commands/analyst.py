from __future__ import annotations

import asyncio
from uuid import uuid4

import click

from dnoscanner.application.analyst import EngagementAnalystService
from dnoscanner.cli_support import CliState, _container, _emit, _ids, _state


def register(cli: click.Group) -> None:
    @cli.group()
    def brief() -> None:
        pass

    @brief.command("run")
    @click.pass_context
    def brief_run(ctx: click.Context) -> None:
        state = _state(ctx)
        workspace_id, engagement_id = _ids(state)
        result = asyncio.run(
            core_analyst(state).run(workspace_id, engagement_id, actor="operator", correlation_id=uuid4())
        )
        _emit(ctx, result)

    @brief.command("show")
    @click.pass_context
    def brief_show(ctx: click.Context) -> None:
        state = _state(ctx)
        workspace_id, engagement_id = _ids(state)
        result = asyncio.run(core_analyst(state).get(workspace_id, engagement_id))
        _emit(ctx, result)

    @brief.command("annotate")
    @click.argument("text")
    @click.pass_context
    def brief_annotate(ctx: click.Context, text: str) -> None:
        state = _state(ctx)
        workspace_id, engagement_id = _ids(state)
        result = asyncio.run(
            core_analyst(state).annotate(
                workspace_id,
                engagement_id,
                text,
                actor="operator",
                correlation_id=uuid4(),
            )
        )
        _emit(ctx, result)

    @cli.group()
    def threat_model() -> None:
        pass

    @threat_model.command("show")
    @click.pass_context
    def threat_model_show(ctx: click.Context) -> None:
        state = _state(ctx)
        workspace_id, engagement_id = _ids(state)
        brief = asyncio.run(core_analyst(state).get(workspace_id, engagement_id))
        _emit(ctx, {"abuse_cases": brief.abuse_cases, "unknowns": brief.unknowns})

    @cli.group()
    def research() -> None:
        pass

    @research.command("queue")
    @click.pass_context
    def research_queue(ctx: click.Context) -> None:
        state = _state(ctx)
        workspace_id, engagement_id = _ids(state)
        brief = asyncio.run(core_analyst(state).get(workspace_id, engagement_id))
        _emit(ctx, brief.research_queue)

    def core_analyst(state: CliState) -> EngagementAnalystService:
        return _container(state).analyst
