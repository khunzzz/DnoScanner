from __future__ import annotations

import asyncio
import contextlib
import logging
import ssl
from collections.abc import Callable
from pathlib import Path
from typing import cast

import click
from temporalio.worker import Worker
from uvicorn import Config, Server

from dnoscanner.application.remote import RemoteControlService, RemoteWatchService, RemoteWorkerService
from dnoscanner.cli_support import _container, _state, _temporal_client
from dnoscanner.infrastructure.management_api import create_management_app
from dnoscanner.infrastructure.postgres.outbox import PostgresOutboxRelay
from dnoscanner.infrastructure.security.oidc import OIDCAuthenticator
from dnoscanner.infrastructure.security.tls import MutualTLSConfig, create_server_context
from dnoscanner.infrastructure.temporal.control import TemporalAutonomousControlGateway, TemporalEventPublisher

logger = logging.getLogger(__name__)


def register(cli: click.Group) -> None:
    @cli.group()
    def worker() -> None:
        pass

    @worker.command("run")
    @click.pass_context
    def worker_run(ctx: click.Context) -> None:
        state = _state(ctx)
        core = _container(state)
        settings = state.settings

        async def run() -> None:
            client = await _temporal_client(state)
            relay = PostgresOutboxRelay(
                settings.database.dsn.get_secret_value(),
                TemporalEventPublisher(client),
                pool=core.database_pool,
            )

            async def publish_events() -> None:
                while True:
                    try:
                        published = await relay.run_once()
                        if published:
                            logger.debug("outbox relay published events", extra={"published": published})
                    except Exception as exc:
                        logger.error(
                            "outbox relay iteration failed",
                            extra={"error": f"{type(exc).__name__}: {exc}"[:300]},
                        )
                    await asyncio.sleep(0.2)

            relay_task = asyncio.create_task(publish_events())
            try:
                logger.info(
                    "temporal worker starting",
                    extra={
                        "task_queue": settings.temporal.task_queue,
                        "temporal_address": settings.temporal.address,
                        "namespace": settings.temporal.namespace,
                    },
                )
                async with Worker(
                    client,
                    task_queue=settings.temporal.task_queue,
                    workflows=list(core.workflows()),
                    activities=list(core.activity_handlers()),
                ):
                    logger.info("temporal worker ready", extra={"task_queue": settings.temporal.task_queue})
                    await asyncio.Event().wait()
            finally:
                logger.info("temporal worker shutting down")
                relay_task.cancel()
                await asyncio.gather(relay_task, return_exceptions=True)
                await core.close()

        with contextlib.suppress(KeyboardInterrupt):
            asyncio.run(run())

    @worker.command("serve")
    @click.option("--host", default="127.0.0.1")
    @click.option("--port", type=click.IntRange(1, 65535), default=8443)
    @click.option("--certificate", type=click.Path(exists=True, path_type=Path))
    @click.option("--private-key", type=click.Path(exists=True, path_type=Path))
    @click.option("--certificate-authority", type=click.Path(exists=True, path_type=Path))
    @click.option("--crl", type=click.Path(exists=True, path_type=Path))
    @click.pass_context
    def worker_serve(
        ctx: click.Context,
        host: str,
        port: int,
        certificate: Path | None,
        private_key: Path | None,
        certificate_authority: Path | None,
        crl: Path | None,
    ) -> None:
        state = _state(ctx)
        if not state.settings.oidc.jwks_url or not state.settings.oidc.issuer:
            raise RuntimeError("Remote worker requires OIDC JWKS URL and issuer")
        tls_values = (certificate, private_key, certificate_authority)
        if any(value is not None for value in tls_values) and not all(value is not None for value in tls_values):
            raise ValueError("mTLS requires certificate, private key, and certificate authority")
        tls = None
        if all(value is not None for value in tls_values):
            tls = MutualTLSConfig(
                certificate=cast(Path, certificate),
                private_key=cast(Path, private_key),
                certificate_authority=cast(Path, certificate_authority),
                certificate_revocation_list=crl,
            )
        core = _container(state)

        async def serve() -> None:
            client = await _temporal_client(state)
            authenticator = OIDCAuthenticator(
                state.settings.oidc.jwks_url,
                issuer=state.settings.oidc.issuer,
                audience=state.settings.oidc.audience,
            )
            app = create_management_app(
                authenticator,
                RemoteWatchService(core.watch),
                RemoteControlService(TemporalAutonomousControlGateway(client)),
                RemoteWorkerService(core.workers),
            )
            ssl_factory: Callable[[Config, Callable[[], ssl.SSLContext]], ssl.SSLContext] | None = None
            if tls is not None:

                def tls_factory(_config: Config, _factory: Callable[[], ssl.SSLContext]) -> ssl.SSLContext:
                    return create_server_context(tls)

                ssl_factory = tls_factory
            server = Server(
                Config(
                    app,
                    host=host,
                    port=port,
                    log_level="info",
                    log_config=None,
                    ssl_context_factory=ssl_factory,
                )
            )
            try:
                await server.serve()
            finally:
                await core.close()

        with contextlib.suppress(KeyboardInterrupt):
            asyncio.run(serve())
