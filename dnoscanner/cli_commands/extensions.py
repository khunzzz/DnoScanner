from __future__ import annotations

import asyncio
from pathlib import Path
from uuid import uuid4

import click

from dnoscanner.cli_support import _container, _emit, _state
from dnoscanner.contracts.extensions import ExtensionManifest
from dnoscanner.domain.ids import WorkspaceId


def register(cli: click.Group) -> None:
    @cli.group()
    def extension() -> None:
        pass

    @extension.command("publish")
    @click.argument("path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
    @click.option("--core-version", default="0.1.0")
    @click.pass_context
    def publish(ctx: click.Context, path: Path, core_version: str) -> None:
        state = _state(ctx)
        if state.workspace is None:
            raise click.UsageError("--workspace is required")
        workspace_id = WorkspaceId(state.workspace)
        service = _container(state).publications
        if service is None:
            raise click.ClickException("Extension publication requires a configured hardened sandbox")
        manifest = ExtensionManifest.model_validate_json(path.read_bytes())
        result = asyncio.run(
            service.publish(
                workspace_id,
                manifest,
                core_version=core_version,
                actor="operator",
                correlation_id=uuid4(),
            )
        )
        _emit(ctx, result, summary=f"{result.name}:{result.extension_version} {result.state.value}")
