from __future__ import annotations

import asyncio
from pathlib import Path
from uuid import UUID, uuid4

import click

from dnoscanner.application.offline import verify_evidence_package
from dnoscanner.cli_support import _container, _emit, _ids, _state, _temporal_client
from dnoscanner.contracts.findings import FindingSubmission
from dnoscanner.contracts.workflows import VerificationWorkflowInput
from dnoscanner.domain.ids import (
    FindingId,
    VerificationId,
    WorkspaceId,
)
from dnoscanner.domain.verification import VerificationProfile
from dnoscanner.infrastructure.temporal.verification import VerificationWorkflow


async def _verify(
    ctx: click.Context,
    finding_id: UUID,
    target_build: str | None,
    parent_run_id: UUID | None,
    wait: bool,
) -> dict[str, object]:
    state = _state(ctx)
    workspace_id, _ = _ids(state)
    core = _container(state)
    if parent_run_id is None:
        run = await core.verification.start_validation(
            workspace_id,
            FindingId(finding_id),
            target_build,
            actor="operator",
            correlation_id=uuid4(),
        )
    else:
        run = await core.verification.start_retest(
            workspace_id,
            FindingId(finding_id),
            VerificationId(parent_run_id),
            target_build or "",
            actor="operator",
            correlation_id=uuid4(),
        )
    if not wait:
        return {"run": run}
    client = await _temporal_client(state)
    handle = await client.start_workflow(
        VerificationWorkflow.run,
        VerificationWorkflowInput(
            workspace_id=workspace_id,
            run_id=run.id,
            expected_run_version=run.version,
            profile=VerificationProfile("generic", 1),
            actor="operator",
        ),
        id=f"verification-{run.id}",
        task_queue=state.settings.temporal.task_queue,
    )
    result = await handle.result()
    return {"run": run, "result": result}


def register(cli: click.Group) -> None:
    @cli.group()
    def finding() -> None:
        pass

    @finding.command("list")
    @click.pass_context
    def finding_list(ctx: click.Context) -> None:
        workspace_id, engagement_id = _ids(_state(ctx))
        result = asyncio.run(_container(_state(ctx)).findings.list(workspace_id, engagement_id))
        _emit(ctx, result)

    @finding.command("show")
    @click.argument("finding_id", type=UUID)
    @click.pass_context
    def finding_show(ctx: click.Context, finding_id: UUID) -> None:
        workspace_id, _ = _ids(_state(ctx))
        result = asyncio.run(_container(_state(ctx)).findings.get(workspace_id, FindingId(finding_id)))
        _emit(ctx, result)

    @finding.command("submit")
    @click.argument("submission", type=click.Path(exists=True, dir_okay=False, path_type=Path))
    @click.pass_context
    def finding_submit(ctx: click.Context, submission: Path) -> None:
        workspace_id, engagement_id = _ids(_state(ctx))
        request = FindingSubmission.model_validate_json(submission.read_bytes())
        finding, evidence = request.build(engagement_id)
        result = asyncio.run(
            _container(_state(ctx)).findings.submit(
                workspace_id,
                finding,
                evidence,
                actor="operator",
                correlation_id=uuid4(),
            )
        )
        _emit(ctx, result)

    @finding.command("validate")
    @click.argument("finding_id", type=UUID)
    @click.option("--target-build", default=None)
    @click.option("--wait", is_flag=True)
    @click.pass_context
    def finding_validate(ctx: click.Context, finding_id: UUID, target_build: str | None, wait: bool) -> None:
        _emit(ctx, asyncio.run(_verify(ctx, finding_id, target_build, None, wait)))

    @finding.command("retest")
    @click.argument("finding_id", type=UUID)
    @click.argument("parent_run_id", type=UUID)
    @click.option("--target-build", required=True)
    @click.option("--wait", is_flag=True)
    @click.pass_context
    def finding_retest(
        ctx: click.Context,
        finding_id: UUID,
        parent_run_id: UUID,
        target_build: str,
        wait: bool,
    ) -> None:
        _emit(ctx, asyncio.run(_verify(ctx, finding_id, target_build, parent_run_id, wait)))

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
