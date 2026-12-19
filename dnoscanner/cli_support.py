from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast
from uuid import UUID

import click
from pydantic import BaseModel, TypeAdapter
from temporalio.client import Client
from temporalio.contrib.pydantic import pydantic_data_converter

from .composition import CoreContainer, postgres_web
from .contracts.mailbox import MailboxKind
from .domain.ids import EngagementId, WorkspaceId
from .infrastructure.agents.analyst import PydanticAIAnalyst
from .infrastructure.agents.factory import create_planner
from .infrastructure.agents.verifier import PydanticAIVerifier
from .infrastructure.artifacts.local import LocalArtifactStore
from .infrastructure.browser.playwright import PlaywrightBrowserEngine
from .infrastructure.caido.client import CaidoClient
from .infrastructure.firecracker.provider import FirecrackerConfig
from .infrastructure.http.transport import HttpxTransport
from .infrastructure.mailbox.imap import IMAPProvider
from .infrastructure.mailbox.mailpit import MailpitProvider
from .infrastructure.postgres.migrator import PostgresMigrator
from .infrastructure.telemetry import configure_metrics
from .ports.browser import BrowserEngine
from .ports.clock import SystemClock
from .ports.mailbox import MailboxProvider
from .ports.registration import RegistrationBrowser
from .settings import BrowserMode, CoreSettings
from .telemetry import redact_value


@dataclass(frozen=True)
class CliState:
    settings: CoreSettings
    workspace: UUID | None
    engagement: UUID | None
    json_output: bool


def _state(ctx: click.Context) -> CliState:
    value = ctx.find_root().obj
    if not isinstance(value, CliState):
        raise RuntimeError("CLI state is not initialized")
    return value


def _container(state: CliState, *, shadow: bool = False) -> CoreContainer:
    configure_metrics(state.settings.telemetry)
    dsn = state.settings.database.dsn.get_secret_value()
    asyncio.run(PostgresMigrator(dsn).apply())
    firecracker = _firecracker_config(state)
    mailbox: MailboxProvider | None = None
    if state.settings.mailbox.enabled:
        match state.settings.mailbox.kind:
            case MailboxKind.MAILPIT:
                mailbox = MailpitProvider(state.settings.mailbox.endpoint)
            case MailboxKind.IMAP:
                password = state.settings.mailbox.password
                if password is None:
                    raise ValueError("IMAP mailbox requires a password")
                mailbox = IMAPProvider(
                    state.settings.mailbox.endpoint,
                    state.settings.mailbox.username,
                    password.get_secret_value(),
                )
            case _:
                raise ValueError("Unsupported mailbox provider")
    caido = None
    transport = None
    if state.settings.caido.enabled:
        token = state.settings.caido.token
        caido = CaidoClient(
            state.settings.caido.endpoint,
            proxy_url=state.settings.caido.proxy_url,
            token=token.get_secret_value() if token is not None else None,
            timeout_seconds=state.settings.caido.timeout_seconds,
            verify=state.settings.caido.verify_tls,
        )
        transport = HttpxTransport(
            proxy_url=state.settings.caido.proxy_url,
            verify=state.settings.caido.verify_tls,
        )
    browser_engine: BrowserEngine | None = None
    registration_browser: RegistrationBrowser | None = None
    if state.settings.browser.enabled:
        match state.settings.browser.mode:
            case BrowserMode.SANDBOX:
                pass
            case BrowserMode.HOST:
                browser_engine = PlaywrightBrowserEngine()
                registration_browser = browser_engine
            case _:
                raise ValueError("Unsupported browser mode")
    agents = None
    analyst = None
    verifier = None
    if state.settings.agents.enabled:
        agents = create_planner(state.settings.agents, SystemClock(), shadow=shadow)
        analyst = PydanticAIAnalyst(state.settings.agents)
        verifier = PydanticAIVerifier(state.settings.agents, LocalArtifactStore(state.settings.artifact_root))
    return postgres_web(
        dsn,
        state.settings.artifact_root,
        state.settings.vault_root,
        SystemClock(),
        transport=transport,
        browser_engine=browser_engine,
        browser_image_digest=(
            state.settings.browser.image_digest
            if state.settings.browser.enabled and state.settings.browser.mode == BrowserMode.SANDBOX
            else None
        ),
        browser_backend=state.settings.browser.backend,
        sandbox_proxy_image=state.settings.sandbox_proxy_image,
        firecracker=firecracker,
        mailbox=mailbox,
        registration_browser=registration_browser if mailbox is not None else None,
        email_domain=state.settings.mailbox.email_domain,
        agents=agents,
        analyst=analyst,
        verifier=verifier,
        shadow_mode=shadow,
        caido_gateway=caido,
    )


def _firecracker_config(state: CliState) -> FirecrackerConfig | None:
    settings = state.settings
    values = (
        settings.firecracker_executable,
        settings.firecracker_executable_sha256,
        settings.firecracker_kernel,
        settings.firecracker_kernel_sha256,
        settings.firecracker_rootfs,
        settings.firecracker_rootfs_sha256,
    )
    if all(value is None for value in values):
        return None
    if any(value is None for value in values):
        raise ValueError("Firecracker configuration requires binary/kernel/rootfs paths and hashes")
    return FirecrackerConfig(
        executable=cast(Path, settings.firecracker_executable),
        executable_sha256=cast(str, settings.firecracker_executable_sha256),
        kernel=cast(Path, settings.firecracker_kernel),
        kernel_sha256=cast(str, settings.firecracker_kernel_sha256),
        rootfs=cast(Path, settings.firecracker_rootfs),
        rootfs_sha256=cast(str, settings.firecracker_rootfs_sha256),
        image_digest=settings.firecracker_image_digest,
    )


def _ids(state: CliState) -> tuple[WorkspaceId, EngagementId]:
    if state.workspace is None or state.engagement is None:
        raise click.UsageError("Both --workspace and --engagement are required")
    return WorkspaceId(state.workspace), EngagementId(state.engagement)


def _json_value(value: object) -> Any:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, tuple | list):
        return [_json_value(item) for item in value]
    if isinstance(value, dict):
        return {key: _json_value(item) for key, item in value.items()}
    return TypeAdapter(type(value)).dump_python(value, mode="json")


def _emit(ctx: click.Context, value: object, *, summary: str | None = None) -> None:
    if _state(ctx).json_output or summary is None:
        click.echo(json.dumps(redact_value(_json_value(value)), ensure_ascii=False, sort_keys=True))
    else:
        click.echo(summary)


async def _temporal_client(state: CliState) -> Client:
    return await Client.connect(
        state.settings.temporal.address,
        namespace=state.settings.temporal.namespace,
        data_converter=pydantic_data_converter,
    )
