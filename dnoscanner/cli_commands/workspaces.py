from __future__ import annotations

import asyncio
import ipaddress
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import click

from dnoscanner.cli_support import _container, _emit, _ids, _state
from dnoscanner.config import load_config
from dnoscanner.domain.engagement import Engagement, EngagementState, Goal, Origin, Scope, TcpTarget
from dnoscanner.domain.ids import (
    WorkspaceId,
)


def register(cli: click.Group) -> None:
    @cli.group()
    def workspace() -> None:
        pass

    @workspace.command("create")
    @click.argument("name")
    @click.pass_context
    def workspace_create(ctx: click.Context, name: str) -> None:
        core = _container(_state(ctx))
        result = asyncio.run(core.engagements.create_workspace(name, actor="operator", correlation_id=uuid4()))
        _emit(ctx, result, summary=str(result.id))

    @cli.group()
    def engagement() -> None:
        pass

    @engagement.command("create")
    @click.argument("config", type=click.Path(exists=True, dir_okay=False, path_type=Path))
    @click.pass_context
    def engagement_create(ctx: click.Context, config: Path) -> None:
        state = _state(ctx)
        if state.workspace is None:
            raise click.UsageError("--workspace is required")
        loaded = load_config(config)
        networks = tuple(ipaddress.ip_network(value) for value in loaded.allowed_cidrs)
        tcp_targets = []
        for value in loaded.tcp_targets:
            parsed = urlsplit(f"//{value}")
            if parsed.hostname is None or parsed.port is None:
                raise ValueError(f"Invalid TCP target: {value}")
            tcp_targets.append(TcpTarget(parsed.hostname, parsed.port))
        scope = Scope(
            version=1,
            authorization_confirmed=loaded.authorization_confirmed,
            origins=tuple(Origin.parse(value) for value in loaded.web_targets),
            tcp_targets=tuple(tcp_targets),
            networks=networks,
        )
        core = _container(state)
        result = asyncio.run(
            core.engagements.create_engagement(
                WorkspaceId(state.workspace),
                loaded.engagement,
                scope,
                (Goal.create("Web assessment", "Fresh replay evidence for selected coverage cells"),),
                actor="operator",
                correlation_id=uuid4(),
            )
        )
        _emit(ctx, result, summary=str(result.id))

    @engagement.command("start")
    @click.pass_context
    def engagement_start(ctx: click.Context) -> None:
        state = _state(ctx)
        workspace_id, engagement_id = _ids(state)
        core = _container(state)

        async def run() -> Engagement:
            current = await core.engagements.get(workspace_id, engagement_id)
            if current.state == EngagementState.DRAFT:
                current = await core.engagements.mark_ready(
                    workspace_id, engagement_id, current.version, actor="operator", correlation_id=uuid4()
                )
            if current.state == EngagementState.READY:
                current = await core.engagements.start(
                    workspace_id, engagement_id, current.version, actor="operator", correlation_id=uuid4()
                )
            return current

        result = asyncio.run(run())
        _emit(ctx, result, summary=f"{result.id} {result.state.value}")

    @engagement.command("report")
    @click.option("--format", "formats", default="json,md,html,zip")
    @click.option("--output", type=click.Path(file_okay=False, path_type=Path), default=Path())
    @click.pass_context
    def engagement_report(ctx: click.Context, formats: str, output: Path) -> None:
        state = _state(ctx)
        workspace_id, engagement_id = _ids(state)
        requested = tuple(item.strip() for item in formats.split(",") if item.strip())
        exported = asyncio.run(_container(state).reporting.export(workspace_id, engagement_id, requested))
        output.mkdir(parents=True, exist_ok=True)
        paths = []
        for format_name, payload in exported.items():
            path = output / f"engagement-{engagement_id}.{format_name}"
            path.write_bytes(payload)
            paths.append(str(path))
        _emit(ctx, {"files": paths})
