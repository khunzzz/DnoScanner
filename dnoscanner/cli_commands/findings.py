from __future__ import annotations

import asyncio
from pathlib import Path
from uuid import UUID, uuid4

import click

from dnoscanner.application.offline import verify_evidence_package
from dnoscanner.cli_support import _container, _emit, _ids, _state
from dnoscanner.domain.ids import (
    FindingId,
    WorkspaceId,
)


def register(cli: click.Group) -> None:
    @cli.group()
    def finding() -> None:
        pass

    @finding.command("severity")
    @click.argument("finding_id", type=UUID)
    @click.option("--vector", required=True)
    @click.option("--rationale", required=True)
    @click.option("--business-risk", required=True)
    @click.pass_context
    def finding_severity(
        ctx: click.Context,
        finding_id: UUID,
        vector: str,
        rationale: str,
        business_risk: str,
    ) -> None:
        state = _state(ctx)
        if state.workspace is None:
            raise click.UsageError("--workspace is required")
        result = asyncio.run(
            _container(state).severity.set_cvss(
                WorkspaceId(state.workspace),
                FindingId(finding_id),
                vector,
                rationale=rationale,
                business_risk=business_risk,
                actor="operator",
                correlation_id=uuid4(),
            )
        )
        _emit(ctx, result)

    @finding.command("export")
    @click.argument("finding_id", type=UUID)
    @click.option("--format", "formats", default="json,md,html,zip")
    @click.option("--output", type=click.Path(file_okay=False, path_type=Path), default=Path())
    @click.pass_context
    def finding_export(ctx: click.Context, finding_id: UUID, formats: str, output: Path) -> None:
        state = _state(ctx)
        workspace_id, engagement_id = _ids(state)
        requested = tuple(item.strip() for item in formats.split(",") if item.strip())
        exported = asyncio.run(
            _container(state).reporting.export(
                workspace_id,
                engagement_id,
                requested,
                finding_id=FindingId(finding_id),
            )
        )
        output.mkdir(parents=True, exist_ok=True)
        paths = []
        for format_name, payload in exported.items():
            path = output / f"finding-{finding_id}.{format_name}"
            path.write_bytes(payload)
            paths.append(str(path))
        _emit(ctx, {"files": paths})

    @cli.group()
    def evidence() -> None:
        pass

    @evidence.command("verify")
    @click.argument("archive", type=click.Path(exists=True, dir_okay=False, path_type=Path))
    @click.pass_context
    def evidence_verify(ctx: click.Context, archive: Path) -> None:
        result = verify_evidence_package(archive.read_bytes())
        _emit(ctx, result)
        if not result.valid:
            raise click.ClickException("Evidence package verification failed")
