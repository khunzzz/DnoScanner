from __future__ import annotations

import asyncio
from uuid import UUID

import click

from dnoscanner.application.providers import probe_provider
from dnoscanner.cli_support import _container, _emit, _ids, _state
from dnoscanner.domain.ids import FindingId
from dnoscanner.infrastructure.agents.factory import create_planner
from dnoscanner.ports.clock import SystemClock


def register(cli: click.Group) -> None:
    @cli.group()
    def model() -> None:
        pass

    @model.command("doctor")
    @click.option("--probe", is_flag=True)
    @click.pass_context
    def model_doctor(ctx: click.Context, probe: bool) -> None:
        config = _state(ctx).settings.agents
        if probe:
            if not config.enabled:
                raise RuntimeError("Provider probe requires an enabled agent provider")
            runtime = create_planner(config, SystemClock(), shadow=True)
            _emit(ctx, asyncio.run(probe_provider(runtime, config)))
            return
        _emit(
            ctx,
            {
                "enabled": config.enabled,
                "provider": config.kind.value,
                "model": config.model,
                "base_url": config.effective_base_url,
                "allow_target_data": config.allow_target_data,
                "api_key_configured": config.api_key is not None,
            },
        )

    @cli.group()
    def caido() -> None:
        pass

    @caido.command("doctor")
    @click.pass_context
    def caido_doctor(ctx: click.Context) -> None:
        core = _container(_state(ctx))
        if core.caido is None:
            raise RuntimeError("Caido integration is disabled")
        _emit(ctx, asyncio.run(core.caido.health()))

    @caido.group("findings")
    def caido_findings() -> None:
        pass

    @caido_findings.command("export")
    @click.argument("finding_id", type=UUID)
    @click.option("--request-id", required=True, help="Caido request ID to associate with the finding")
    @click.pass_context
    def caido_finding_export(ctx: click.Context, finding_id: UUID, request_id: str) -> None:
        state = _state(ctx)
        workspace_id, engagement_id = _ids(state)
        core = _container(state)
        if core.caido is None:
            raise RuntimeError("Caido integration is disabled")
        result = asyncio.run(core.caido.export_finding(workspace_id, engagement_id, FindingId(finding_id), request_id))
        _emit(ctx, result)
