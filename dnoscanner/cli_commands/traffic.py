from __future__ import annotations

import asyncio
from uuid import UUID, uuid4

import click

from dnoscanner.cli_support import _container, _emit, _ids, _state
from dnoscanner.domain.ids import TrafficExchangeId, WorkspaceId


def register(cli: click.Group) -> None:
    @cli.group()
    def traffic() -> None:
        pass

    @traffic.command("list")
    @click.option("--role")
    @click.pass_context
    def traffic_list(ctx: click.Context, role: str | None) -> None:
        state = _state(ctx)
        workspace_id, engagement_id = _ids(state)
        core = _container(state)
        if core.traffic is None:
            raise RuntimeError("Traffic service is unavailable")
        result = asyncio.run(core.traffic.list(workspace_id, engagement_id, role=role))
        _emit(ctx, result)

    @traffic.command("show")
    @click.argument("exchange_id", type=UUID)
    @click.pass_context
    def traffic_show(ctx: click.Context, exchange_id: UUID) -> None:
        state = _state(ctx)
        if state.workspace is None:
            raise click.UsageError("--workspace is required")
        core = _container(state)
        if core.traffic is None:
            raise RuntimeError("Traffic service is unavailable")
        result = asyncio.run(core.traffic.get(WorkspaceId(state.workspace), TrafficExchangeId(exchange_id)))
        _emit(ctx, result)

    @traffic.command("annotate")
    @click.argument("exchange_id", type=UUID)
    @click.argument("text")
    @click.pass_context
    def traffic_annotate(ctx: click.Context, exchange_id: UUID, text: str) -> None:
        state = _state(ctx)
        workspace_id, engagement_id = _ids(state)
        service = _container(state).traffic
        if service is None:
            raise RuntimeError("Traffic service is unavailable")
        result = asyncio.run(
            service.annotate(
                workspace_id,
                engagement_id,
                TrafficExchangeId(exchange_id),
                text,
                actor="operator",
                correlation_id=uuid4(),
            )
        )
        _emit(ctx, result, summary=f"{result.id} exchange={result.exchange_id}")

    @traffic.command("annotations")
    @click.option("--exchange", "exchange_id", type=UUID)
    @click.pass_context
    def traffic_annotations(ctx: click.Context, exchange_id: UUID | None) -> None:
        workspace_id, engagement_id = _ids(_state(ctx))
        service = _container(_state(ctx)).traffic
        if service is None:
            raise RuntimeError("Traffic service is unavailable")
        result = asyncio.run(
            service.annotations(
                workspace_id,
                engagement_id,
                exchange_id=TrafficExchangeId(exchange_id) if exchange_id is not None else None,
            )
        )
        _emit(ctx, result)

    @traffic.command("follow")
    @click.option("--role")
    @click.option("--after", type=click.IntRange(0), default=0)
    @click.option("--once", is_flag=True)
    @click.option("--interval", type=click.FloatRange(0.1, 10), default=1.0)
    @click.pass_context
    def traffic_follow(ctx: click.Context, role: str | None, after: int, once: bool, interval: float) -> None:
        state = _state(ctx)
        workspace_id, engagement_id = _ids(state)
        core = _container(state)
        traffic_service = core.traffic
        if traffic_service is None:
            raise RuntimeError("Traffic service is unavailable")

        async def run() -> None:
            nonlocal after
            seen: set[UUID] = set()
            while True:
                records = await traffic_service.follow(workspace_id, engagement_id, after=after, role=role)
                for record in records:
                    after = max(after, record.sequence)
                    if record.event.event_id not in seen:
                        seen.add(record.event.event_id)
                        _emit(ctx, record.event)
                if once:
                    return
                await asyncio.sleep(interval)

        asyncio.run(run())
