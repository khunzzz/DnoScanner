from __future__ import annotations

import asyncio
from uuid import UUID, uuid4

import click
import uvicorn

from dnoscanner.application.oob import OOBService
from dnoscanner.cli_support import _container, _emit, _ids, _state
from dnoscanner.domain.ids import OOBInteractionId
from dnoscanner.domain.oob import OOBKind
from dnoscanner.infrastructure.oob import create_oob_app
from dnoscanner.infrastructure.oob_dns import DNSCallbackServer
from dnoscanner.infrastructure.oob_email import EmailCallbackServer


def register(cli: click.Group) -> None:
    @cli.group()
    def oob() -> None:
        pass

    @oob.command("register")
    @click.option("--kind", type=click.Choice([item.value for item in OOBKind]), required=True)
    @click.option("--ttl", type=click.IntRange(1, 86_400), default=300)
    @click.pass_context
    def register_interaction(ctx: click.Context, kind: str, ttl: int) -> None:
        workspace_id, engagement_id = _ids(_state(ctx))
        result = asyncio.run(
            _container(_state(ctx)).oob.register(
                workspace_id,
                engagement_id,
                OOBKind(kind),
                ttl_seconds=ttl,
                actor="operator",
                correlation_id=uuid4(),
            )
        )
        _emit(ctx, result, summary=f"{result.id} kind={result.kind.value} expires={result.expires_at.isoformat()}")

    @oob.command("wait")
    @click.argument("interaction_id", type=UUID)
    @click.option("--timeout", type=click.FloatRange(min=0.1), default=30)
    @click.pass_context
    def wait_interaction(ctx: click.Context, interaction_id: UUID, timeout: float) -> None:
        workspace_id, _ = _ids(_state(ctx))
        result = asyncio.run(
            _container(_state(ctx)).oob.wait(workspace_id, OOBInteractionId(interaction_id), timeout_seconds=timeout)
        )
        _emit(ctx, result, summary=f"{result.id} status={result.status.value}")

    @oob.command("serve")
    @click.option("--kind", type=click.Choice([item.value for item in OOBKind]), required=True)
    @click.option("--host", default="127.0.0.1")
    @click.option("--port", type=click.IntRange(0, 65_535), default=0)
    @click.option("--domain", default="oob.local")
    @click.pass_context
    def serve(ctx: click.Context, kind: str, host: str, port: int, domain: str) -> None:
        service = _container(_state(ctx)).oob
        protocol = OOBKind(kind)
        match protocol:
            case OOBKind.HTTP:
                uvicorn.run(create_oob_app(service), host=host, port=port, log_level="warning")
            case OOBKind.DNS:
                asyncio.run(_serve_dns(service, host, port, domain))
            case OOBKind.EMAIL:
                asyncio.run(_serve_email(service, host, port, domain))


async def _serve_dns(service: OOBService, host: str, port: int, domain: str) -> None:
    server = DNSCallbackServer(service, domain, host, port)
    await server.start()
    try:
        await asyncio.Event().wait()
    finally:
        await server.stop()


async def _serve_email(service: OOBService, host: str, port: int, domain: str) -> None:
    server = EmailCallbackServer(service, domain, host, port)
    await asyncio.to_thread(server.start)
    try:
        await asyncio.Event().wait()
    finally:
        await asyncio.to_thread(server.stop)
