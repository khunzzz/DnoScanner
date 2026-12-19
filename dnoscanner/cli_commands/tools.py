from __future__ import annotations

import asyncio
import json
from pathlib import Path
from uuid import UUID, uuid4

import click

from dnoscanner import __version__
from dnoscanner.cli_support import _container, _emit, _ids, _state, _temporal_client
from dnoscanner.contracts.extensions import ExtensionManifest
from dnoscanner.domain.ids import BudgetId, ToolLockId, WorkspaceId
from dnoscanner.infrastructure.temporal.workflows import IntentWorkflow


def register(cli: click.Group) -> None:
    @cli.group()
    def tool() -> None:
        pass

    @tool.command("install")
    @click.argument("manifest", type=click.Path(exists=True, dir_okay=False, path_type=Path))
    @click.pass_context
    def tool_install(ctx: click.Context, manifest: Path) -> None:
        state = _state(ctx)
        if state.workspace is None:
            raise click.UsageError("--workspace is required")
        core = _container(state)
        if core.workspace_tools is None:
            raise click.ClickException("Workspace tools are unavailable")
        workspace_id = WorkspaceId(state.workspace)
        request = ExtensionManifest.model_validate_json(manifest.read_bytes())
        result = asyncio.run(
            core.workspace_tools.install(
                workspace_id,
                request,
                core_version=__version__,
                actor="operator",
                correlation_id=uuid4(),
            )
        )
        _emit(ctx, result)

    @tool.command("list")
    @click.pass_context
    def tool_list(ctx: click.Context) -> None:
        state = _state(ctx)
        if state.workspace is None:
            raise click.UsageError("--workspace is required")
        core = _container(state)
        if core.workspace_tools is None:
            raise click.ClickException("Workspace tools are unavailable")
        result = asyncio.run(core.workspace_tools.current(WorkspaceId(state.workspace)))
        _emit(ctx, result)

    @tool.command("run")
    @click.argument("name")
    @click.option("--version", "version", required=True)
    @click.option("--target", required=True)
    @click.option("--input", "input_json", default="{}")
    @click.option("--lock", "lock_id", type=UUID, default=None)
    @click.option("--budget", "budget_id", type=UUID, required=True)
    @click.option("--idempotency-key", default=None)
    @click.option("--wait", is_flag=True)
    @click.pass_context
    def tool_run(
        ctx: click.Context,
        name: str,
        version: str,
        target: str,
        input_json: str,
        lock_id: UUID | None,
        budget_id: UUID,
        idempotency_key: str | None,
        wait: bool,
    ) -> None:
        state = _state(ctx)
        workspace_id, engagement_id = _ids(state)
        inputs = json.loads(input_json)
        if not isinstance(inputs, dict):
            raise click.UsageError("--input must be a JSON object")

        async def execute() -> dict[str, object]:
            core = _container(state)
            if core.workspace_tools is None:
                raise click.ClickException("Workspace tools are unavailable")
            submission = await core.workspace_tools.submit(
                workspace_id,
                engagement_id,
                BudgetId(budget_id),
                name=name,
                version=version,
                target=target,
                inputs=inputs,
                lock_id=ToolLockId(lock_id) if lock_id is not None else None,
                idempotency_key=idempotency_key,
                actor="operator",
                correlation_id=uuid4(),
            )
            if not wait:
                return {"submission": submission}
            client = await _temporal_client(state)
            handle = await client.start_workflow(
                IntentWorkflow.run,
                submission.input,
                id=submission.workflow_id,
                task_queue=state.settings.temporal.task_queue,
            )
            result = await handle.result()
            return {"submission": submission, "result": result}

        _emit(ctx, asyncio.run(execute()))

    @cli.group("target-profile")
    def target_profile() -> None:
        pass

    @target_profile.command("show")
    @click.pass_context
    def target_profile_show(ctx: click.Context) -> None:
        state = _state(ctx)
        workspace_id, engagement_id = _ids(state)
        core = _container(state)
        if core.target_profiles is None:
            raise click.ClickException("Target profiles are unavailable")
        result = asyncio.run(core.target_profiles.current(workspace_id, engagement_id))
        _emit(ctx, result)

    @target_profile.command("refresh")
    @click.pass_context
    def target_profile_refresh(ctx: click.Context) -> None:
        state = _state(ctx)
        workspace_id, engagement_id = _ids(state)
        core = _container(state)
        if core.target_profiles is None:
            raise click.ClickException("Target profiles are unavailable")
        result = asyncio.run(
            core.target_profiles.refresh(
                workspace_id,
                engagement_id,
                actor="operator",
                correlation_id=uuid4(),
            )
        )
        _emit(ctx, result)
