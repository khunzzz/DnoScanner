from __future__ import annotations

import asyncio
from pathlib import Path
from uuid import uuid4

import click
from pydantic import TypeAdapter

from dnoscanner.cli_support import _container, _emit, _ids, _state
from dnoscanner.domain.business import DomainPack


def register(cli: click.Group) -> None:
    @cli.group("domain-pack")
    def domain_pack() -> None:
        pass

    @domain_pack.command("install")
    @click.argument("path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
    @click.pass_context
    def domain_pack_install(ctx: click.Context, path: Path) -> None:
        state = _state(ctx)
        workspace_id, engagement_id = _ids(state)
        pack = TypeAdapter(DomainPack).validate_json(path.read_bytes())
        if pack.engagement_id != engagement_id:
            raise click.ClickException("Domain pack belongs to another engagement")
        result = asyncio.run(
            _container(state).domain_packs.install(
                workspace_id,
                pack,
                actor="operator",
                correlation_id=uuid4(),
            )
        )
        _emit(ctx, result)

    @cli.group()
    def bpg() -> None:
        pass

    @bpg.command("show")
    @click.pass_context
    def bpg_show(ctx: click.Context) -> None:
        state = _state(ctx)
        workspace_id, engagement_id = _ids(state)
        result = asyncio.run(_container(state).domain_packs.graph(workspace_id, engagement_id))
        _emit(ctx, result)
