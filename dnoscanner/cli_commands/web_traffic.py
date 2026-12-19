from __future__ import annotations

import asyncio
from pathlib import Path
from uuid import UUID, uuid4

import click

from dnoscanner.cli_support import _container, _emit, _ids, _state, _temporal_client
from dnoscanner.contracts.protocols import ProtocolKind
from dnoscanner.contracts.traffic import ReplayMode
from dnoscanner.domain.engagement import Origin
from dnoscanner.domain.ids import (
    BudgetId,
    RequestTemplateId,
)
from dnoscanner.infrastructure.temporal.workflows import IntentWorkflow


def register(cli: click.Group) -> None:
    @cli.group()
    def har() -> None:
        pass

    @har.command("import")
    @click.argument("path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
    @click.option("--role", required=True)
    @click.pass_context
    def har_import(ctx: click.Context, path: Path, role: str) -> None:
        state = _state(ctx)
        workspace_id, engagement_id = _ids(state)
        core = _container(state)
        if core.har_import is None:
            raise RuntimeError("HAR import is unavailable")
        with path.open("rb") as stream:
            payload = stream.read(state.settings.har_max_bytes + 1)
        result = asyncio.run(
            core.har_import.import_bytes(
                workspace_id,
                engagement_id,
                payload,
                role=role,
                actor="operator",
                correlation_id=uuid4(),
            )
        )
        _emit(ctx, result, summary=f"{result.receipt.id} templates={result.imported_entries}")

    @cli.group("storage-state")
    def storage_state() -> None:
        pass

    @storage_state.command("import")
    @click.argument("path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
    @click.option("--origin", required=True)
    @click.option("--role", required=True)
    @click.pass_context
    def storage_state_import(ctx: click.Context, path: Path, origin: str, role: str) -> None:
        state = _state(ctx)
        workspace_id, engagement_id = _ids(state)
        core = _container(state)
        if core.storage_states is None:
            raise RuntimeError("Storage-state import is unavailable")
        result = asyncio.run(
            core.storage_states.import_bytes(
                workspace_id,
                engagement_id,
                Origin.parse(origin),
                role,
                path.read_bytes(),
                actor="operator",
                correlation_id=uuid4(),
            )
        )
        _emit(ctx, result, summary=f"{result.id} version={result.version}")

    @cli.command()
    @click.argument("template_id", type=UUID)
    @click.option("--budget", "budget_id", type=UUID, required=True)
    @click.option("--role", required=True)
    @click.option("--mode", type=click.Choice([item.value for item in ReplayMode]), default=ReplayMode.PROOF.value)
    @click.option("--noise-profile", type=click.Choice(["passive", "low", "normal", "aggressive"]), default="normal")
    @click.option(
        "--protocol", type=click.Choice([item.value for item in ProtocolKind]), default=ProtocolKind.HTTP1.value
    )
    @click.option("--idempotency-key")
    @click.option("--wait", is_flag=True)
    @click.pass_context
    def replay(
        ctx: click.Context,
        template_id: UUID,
        budget_id: UUID,
        role: str,
        mode: str,
        noise_profile: str,
        protocol: str,
        idempotency_key: str | None,
        wait: bool,
    ) -> None:
        state = _state(ctx)
        workspace_id, engagement_id = _ids(state)
        core = _container(state)
        replay_service = core.replay
        if replay_service is None:
            raise RuntimeError("Replay is unavailable")

        async def run() -> dict[str, object]:
            submission = await replay_service.create(
                workspace_id,
                engagement_id,
                RequestTemplateId(template_id),
                BudgetId(budget_id),
                role=role,
                replay_mode=ReplayMode(mode),
                idempotency_key=idempotency_key,
                noise_profile=noise_profile,
                protocol=ProtocolKind(protocol),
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
                result = await handle.result()
                output["result"] = result.model_dump(mode="json")
            return output

        result = asyncio.run(run())
        _emit(ctx, result, summary=f"{result['workflow_id']} action={result['action_id']}")
