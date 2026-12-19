from __future__ import annotations

import asyncio
from pathlib import Path
from uuid import UUID, uuid4

import click

from dnoscanner.cli_support import _container, _emit, _ids, _state, _temporal_client
from dnoscanner.contracts.manual import RequestEdit
from dnoscanner.contracts.protocols import ProtocolKind
from dnoscanner.contracts.traffic import BodySpec, HeaderSpec, ReplayMode, ValueSpec
from dnoscanner.domain.ids import BudgetId, InterceptId, RequestTemplateId
from dnoscanner.domain.manual import InterceptedRequest
from dnoscanner.infrastructure.temporal.workflows import IntentWorkflow


def _header(value: str) -> HeaderSpec:
    name, separator, content = value.partition(":")
    if not separator or not name:
        raise click.BadParameter("Header must use NAME:VALUE")
    return HeaderSpec(name=name, value=ValueSpec(value=content.lstrip()))


def register(cli: click.Group) -> None:
    @cli.group()
    def intercept() -> None:
        pass

    @intercept.command("hold")
    @click.argument("template_id", type=UUID)
    @click.pass_context
    def hold(ctx: click.Context, template_id: UUID) -> None:
        workspace_id, engagement_id = _ids(_state(ctx))
        service = _container(_state(ctx)).intercepts
        if service is None:
            raise RuntimeError("Intercept service is unavailable")
        result = asyncio.run(
            service.hold(
                workspace_id,
                engagement_id,
                RequestTemplateId(template_id),
                actor="operator",
                correlation_id=uuid4(),
            )
        )
        _emit(ctx, result, summary=f"{result.id} state={result.state.value}")

    @intercept.command("modify")
    @click.argument("intercept_id", type=UUID)
    @click.option("--method")
    @click.option("--path")
    @click.option("--set-header", "headers", multiple=True, metavar="NAME:VALUE")
    @click.option("--drop-header", "dropped", multiple=True)
    @click.option("--body", type=click.Path(exists=True, dir_okay=False, path_type=Path))
    @click.option("--media-type", default="application/octet-stream")
    @click.option("--clear-body", is_flag=True)
    @click.pass_context
    def modify(
        ctx: click.Context,
        intercept_id: UUID,
        method: str | None,
        path: str | None,
        headers: tuple[str, ...],
        dropped: tuple[str, ...],
        body: Path | None,
        media_type: str,
        clear_body: bool,
    ) -> None:
        state = _state(ctx)
        workspace_id, engagement_id = _ids(state)
        core = _container(state)
        service = core.intercepts
        if service is None:
            raise RuntimeError("Intercept service is unavailable")
        body_payload = body.read_bytes() if body is not None else None
        if body_payload is not None and len(body_payload) > 1_000_000:
            raise click.ClickException("Manual request body exceeds 1000000 bytes")

        async def run() -> InterceptedRequest:
            body_spec = None
            if body_payload is not None:
                artifact = await core.artifacts.put(
                    engagement_id, body_payload, media_type, "manual-edit", acl=("sensitive",)
                )
                body_spec = BodySpec(artifact=artifact, media_type=media_type)
            return await service.modify(
                workspace_id,
                InterceptId(intercept_id),
                RequestEdit(
                    method=method.upper() if method else None,
                    path=path,
                    set_headers=tuple(_header(value) for value in headers),
                    drop_headers=dropped,
                    body=body_spec,
                    clear_body=clear_body,
                ),
                actor="operator",
                correlation_id=uuid4(),
            )

        result = asyncio.run(run())
        _emit(ctx, result, summary=f"{result.id} template={result.current_template_id}")

    @intercept.command("forward")
    @click.argument("intercept_id", type=UUID)
    @click.option("--budget", "budget_id", type=UUID, required=True)
    @click.option("--role", required=True)
    @click.option("--mode", type=click.Choice([item.value for item in ReplayMode]), default=ReplayMode.PROOF.value)
    @click.option(
        "--protocol", type=click.Choice([item.value for item in ProtocolKind]), default=ProtocolKind.HTTP1.value
    )
    @click.option("--noise-profile", type=click.Choice(["passive", "low", "normal", "aggressive"]), default="normal")
    @click.option("--requires-approval", is_flag=True)
    @click.option("--wait", is_flag=True)
    @click.pass_context
    def forward(
        ctx: click.Context,
        intercept_id: UUID,
        budget_id: UUID,
        role: str,
        mode: str,
        protocol: str,
        noise_profile: str,
        requires_approval: bool,
        wait: bool,
    ) -> None:
        state = _state(ctx)
        workspace_id, _ = _ids(state)
        service = _container(state).intercepts
        if service is None:
            raise RuntimeError("Intercept service is unavailable")

        async def run() -> dict[str, object]:
            submission = await service.forward(
                workspace_id,
                InterceptId(intercept_id),
                BudgetId(budget_id),
                role=role,
                replay_mode=ReplayMode(mode),
                protocol=ProtocolKind(protocol),
                noise_profile=noise_profile,
                requires_approval=requires_approval,
                actor="operator",
                correlation_id=uuid4(),
            )
            client = await _temporal_client(state)
            handle = await client.start_workflow(
                IntentWorkflow.run,
                submission.input,
                id=submission.workflow_id,
                task_queue=state.settings.temporal.task_queue,
            )
            output: dict[str, object] = {
                "workflow_id": submission.workflow_id,
                "action_id": str(submission.input.action.id),
                "duplicate": submission.duplicate,
            }
            if wait:
                output["result"] = (await handle.result()).model_dump(mode="json")
            return output

        result = asyncio.run(run())
        _emit(ctx, result, summary=f"{result['workflow_id']} action={result['action_id']}")

    @intercept.command("drop")
    @click.argument("intercept_id", type=UUID)
    @click.pass_context
    def drop(ctx: click.Context, intercept_id: UUID) -> None:
        workspace_id, _ = _ids(_state(ctx))
        service = _container(_state(ctx)).intercepts
        if service is None:
            raise RuntimeError("Intercept service is unavailable")
        result = asyncio.run(
            service.drop(workspace_id, InterceptId(intercept_id), actor="operator", correlation_id=uuid4())
        )
        _emit(ctx, result, summary=f"{result.id} state={result.state.value}")
