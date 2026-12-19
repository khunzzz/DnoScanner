from __future__ import annotations

import asyncio
from enum import StrEnum
from pathlib import Path
from uuid import UUID, uuid4

import click

from dnoscanner.cli_support import _container, _emit, _ids, _state
from dnoscanner.domain.ids import SourceSnapshotId


class SourceQueryKind(StrEnum):
    SYMBOLS = "symbols"
    ROUTES = "routes"
    CALLS = "calls"
    DATAFLOWS = "dataflows"


def _query(
    ctx: click.Context,
    snapshot_id: UUID,
    role: str,
    query: str,
    kind: SourceQueryKind,
    method: str | None = None,
) -> None:
    workspace_id, engagement_id = _ids(_state(ctx))
    service = _container(_state(ctx)).source_queries

    async def run() -> object:
        match kind:
            case SourceQueryKind.SYMBOLS:
                return await service.symbols(
                    workspace_id, engagement_id, SourceSnapshotId(snapshot_id), role=role, query=query
                )
            case SourceQueryKind.ROUTES:
                return await service.routes(
                    workspace_id,
                    engagement_id,
                    SourceSnapshotId(snapshot_id),
                    role=role,
                    query=query,
                    method=method,
                )
            case SourceQueryKind.CALLS:
                return await service.calls(
                    workspace_id, engagement_id, SourceSnapshotId(snapshot_id), role=role, query=query
                )
            case SourceQueryKind.DATAFLOWS:
                return await service.dataflows(
                    workspace_id, engagement_id, SourceSnapshotId(snapshot_id), role=role, query=query
                )

    _emit(ctx, asyncio.run(run()))


def register(cli: click.Group) -> None:
    @cli.group()
    def source() -> None:
        pass

    @source.command("import")
    @click.argument("root", type=click.Path(exists=True, file_okay=False, path_type=Path))
    @click.option("--role", default="analyst")
    @click.pass_context
    def source_import(ctx: click.Context, root: Path, role: str) -> None:
        state = _state(ctx)
        workspace_id, engagement_id = _ids(state)
        result = asyncio.run(
            _container(state).source.import_directory(
                workspace_id,
                engagement_id,
                root,
                role=role,
                actor="operator",
                correlation_id=uuid4(),
            )
        )
        _emit(ctx, result)

    @source.command("symbols")
    @click.argument("snapshot_id", type=UUID)
    @click.argument("query", required=False, default="")
    @click.option("--role", default="analyst")
    @click.pass_context
    def symbols(ctx: click.Context, snapshot_id: UUID, query: str, role: str) -> None:
        _query(ctx, snapshot_id, role, query, SourceQueryKind.SYMBOLS)

    @source.command("routes")
    @click.argument("snapshot_id", type=UUID)
    @click.argument("query", required=False, default="")
    @click.option("--role", default="analyst")
    @click.option("--method")
    @click.pass_context
    def routes(ctx: click.Context, snapshot_id: UUID, query: str, role: str, method: str | None) -> None:
        _query(ctx, snapshot_id, role, query, SourceQueryKind.ROUTES, method)

    @source.command("calls")
    @click.argument("snapshot_id", type=UUID)
    @click.argument("query", required=False, default="")
    @click.option("--role", default="analyst")
    @click.pass_context
    def calls(ctx: click.Context, snapshot_id: UUID, query: str, role: str) -> None:
        _query(ctx, snapshot_id, role, query, SourceQueryKind.CALLS)

    @source.command("dataflows")
    @click.argument("snapshot_id", type=UUID)
    @click.argument("query", required=False, default="")
    @click.option("--role", default="analyst")
    @click.pass_context
    def dataflows(ctx: click.Context, snapshot_id: UUID, query: str, role: str) -> None:
        _query(ctx, snapshot_id, role, query, SourceQueryKind.DATAFLOWS)
