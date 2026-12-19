from __future__ import annotations

import asyncio
from uuid import UUID, uuid4

import click

from dnoscanner.application.freehand import FreehandService
from dnoscanner.cli_support import _container, _emit, _ids, _state, _temporal_client
from dnoscanner.contracts.sandbox import NetworkProfile, SandboxBackend
from dnoscanner.domain.ids import (
    BudgetId,
)
from dnoscanner.infrastructure.agents.freehand import PydanticAIFreehand
from dnoscanner.infrastructure.temporal.freehand import TemporalFreehandRunner
from dnoscanner.ports.clock import SystemClock
from dnoscanner.ports.freehand import FreehandResult


def register(cli: click.Group) -> None:
    @cli.group()
    def freehand() -> None:
        pass

    @freehand.command("run")
    @click.argument("goal")
    @click.option("--budget", "budget_id", type=UUID, required=True)
    @click.option("--image", "image_digest", required=True)
    @click.option("--backend", type=click.Choice(["docker", "gvisor"]), default="gvisor")
    @click.option("--network", type=click.Choice(["none", "scoped"]), default="scoped")
    @click.option("--runtime", type=click.FloatRange(1, 86_400), default=1800)
    @click.option("--max-command-timeout", type=click.FloatRange(1, 3600), default=3600)
    @click.option("--authorized", is_flag=True)
    @click.pass_context
    def freehand_run(
        ctx: click.Context,
        goal: str,
        budget_id: UUID,
        image_digest: str,
        backend: str,
        network: str,
        runtime: float,
        max_command_timeout: float,
        authorized: bool,
    ) -> None:
        state = _state(ctx)
        workspace_id, engagement_id = _ids(state)
        core = _container(state)
        sandbox_service = core.sandbox
        if sandbox_service is None:
            raise RuntimeError("Sandbox service is unavailable")
        if not state.settings.agents.enabled:
            raise RuntimeError("Freehand requires an enabled agent provider")
        clock = SystemClock()

        async def execute() -> FreehandResult:
            client = await _temporal_client(state)
            runner = TemporalFreehandRunner(
                client, state.settings.temporal.task_queue, core.uow_factory, core.artifacts
            )
            service = FreehandService(
                core.uow_factory,
                sandbox_service,
                PydanticAIFreehand(state.settings.agents),
                runner,
                core.evidence,
                clock,
                state.settings.vault_root.parent / "freehand",
                backend=SandboxBackend(backend),
                image_digest=image_digest,
                network=NetworkProfile(mode=network),
                max_runtime_seconds=runtime,
                max_command_timeout_seconds=max_command_timeout,
            )
            return await service.run(
                workspace_id,
                engagement_id,
                BudgetId(budget_id),
                goal,
                authorized=authorized,
                actor="operator",
                correlation_id=uuid4(),
            )

        _emit(ctx, asyncio.run(execute()))
