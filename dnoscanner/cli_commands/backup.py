from __future__ import annotations

import asyncio
import stat
from pathlib import Path
from uuid import uuid4

import click

from dnoscanner.application.backup import BackupService
from dnoscanner.cli_support import _container, _emit, _state
from dnoscanner.domain.ids import WorkspaceId


def _service(ctx: click.Context) -> BackupService:
    service = _container(_state(ctx)).backup
    if service is None:
        raise click.ClickException("Backup requires the PostgreSQL production profile")
    return service


def _key(path: Path) -> bytes:
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o077:
        raise click.ClickException("Backup key file must not be accessible by group or others")
    return path.read_bytes()


def _write(path: Path, payload: bytes) -> None:
    with path.open("xb") as stream:
        path.chmod(0o600)
        stream.write(payload)


def register(cli: click.Group) -> None:
    @cli.group()
    def backup() -> None:
        pass

    @backup.command("create")
    @click.option("--output", type=click.Path(dir_okay=False, path_type=Path), required=True)
    @click.option("--key-output", type=click.Path(dir_okay=False, path_type=Path), required=True)
    @click.pass_context
    def create(ctx: click.Context, output: Path, key_output: Path) -> None:
        state = _state(ctx)
        if state.workspace is None:
            raise click.UsageError("--workspace is required")
        result = asyncio.run(_service(ctx).create(WorkspaceId(state.workspace)))
        _write(output, result.payload)
        _write(key_output, result.key)
        _emit(ctx, result.manifest, summary=f"{result.manifest.backup_id} artifacts={result.manifest.artifact_count}")

    @backup.command("inspect")
    @click.argument("archive", type=click.Path(exists=True, dir_okay=False, path_type=Path))
    @click.pass_context
    def inspect(ctx: click.Context, archive: Path) -> None:
        result = asyncio.run(_service(ctx).inspect(archive.read_bytes()))
        _emit(ctx, result)

    @backup.command("verify")
    @click.argument("archive", type=click.Path(exists=True, dir_okay=False, path_type=Path))
    @click.option("--key", "key_path", type=click.Path(exists=True, dir_okay=False, path_type=Path), required=True)
    @click.pass_context
    def verify(ctx: click.Context, archive: Path, key_path: Path) -> None:
        result = asyncio.run(_service(ctx).verify(archive.read_bytes(), _key(key_path)))
        _emit(ctx, result, summary=f"{result.backup_id} valid={result.valid}")

    @backup.command("restore")
    @click.argument("archive", type=click.Path(exists=True, dir_okay=False, path_type=Path))
    @click.option("--key", "key_path", type=click.Path(exists=True, dir_okay=False, path_type=Path), required=True)
    @click.pass_context
    def restore(ctx: click.Context, archive: Path, key_path: Path) -> None:
        service = _service(ctx)
        payload = archive.read_bytes()
        state = _state(ctx)
        if state.workspace is not None:
            manifest = asyncio.run(service.inspect(payload))
            if manifest.workspace_id != WorkspaceId(state.workspace):
                raise click.ClickException("Backup belongs to another workspace")
        result = asyncio.run(service.restore(payload, _key(key_path), actor="operator", correlation_id=uuid4()))
        _emit(ctx, result, summary=f"{result.backup_id} restored={result.aggregate_count}")
