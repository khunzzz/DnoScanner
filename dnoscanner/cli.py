from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import click
import yaml
from pydantic import BaseModel, TypeAdapter
from temporalio.client import Client
from temporalio.worker import Worker

from . import __version__
from .application.analyst import EngagementAnalystService
from .application.compaction import ContextCompactor
from .application.errors import ApplicationError
from .application.evaluation import compare_agent_modes
from .application.freehand import FreehandService
from .application.knowledge import SourceResult
from .application.offline import verify_evidence_package
from .application.planning import PlanningResult, PlanningSignals
from .composition import CoreContainer, postgres_web
from .config import load_config
from .contracts.mailbox import MailboxKind
from .contracts.sandbox import NetworkProfile, SandboxBackend
from .contracts.traffic import ReplayMode
from .contracts.workflows import AutonomousControl, AutonomousWorkflowInput, IntentCompletion
from .domain.budget import Usage
from .domain.business import DomainPack
from .domain.engagement import Engagement, EngagementState, Goal, Origin, Scope, TcpTarget
from .domain.evidence import EvidenceRole
from .domain.ids import (
    ArtifactId,
    AssetId,
    BudgetId,
    DocumentId,
    EngagementId,
    FindingId,
    KnowledgeSourceId,
    RequestTemplateId,
    TrafficExchangeId,
    WorkspaceId,
)
from .domain.knowledge import KnowledgeSourceKind
from .domain.secrets import SecretRef
from .infrastructure.agents.analyst import PydanticAIAnalyst
from .infrastructure.agents.factory import create_planner
from .infrastructure.agents.freehand import PydanticAIFreehand
from .infrastructure.browser.playwright import PlaywrightBrowserEngine
from .infrastructure.caido.client import CaidoClient
from .infrastructure.firecracker.provider import FirecrackerConfig
from .infrastructure.http.transport import HttpxTransport
from .infrastructure.mailbox.imap import IMAPProvider
from .infrastructure.mailbox.mailpit import MailpitProvider
from .infrastructure.postgres.migrator import PostgresMigrator
from .infrastructure.temporal.autonomous import AutonomousWorkflow
from .infrastructure.temporal.freehand import TemporalFreehandRunner
from .infrastructure.temporal.workflows import IntentWorkflow
from .ports.agents import PlanningContext
from .ports.clock import SystemClock
from .ports.freehand import FreehandResult
from .ports.mailbox import MailboxProvider
from .settings import CoreSettings, get_settings
from .telemetry import redact_value


@dataclass(frozen=True)
class CliState:
    settings: CoreSettings
    workspace: UUID | None
    engagement: UUID | None
    json_output: bool


class GreenblastGroup(click.Group):
    def invoke(self, ctx: click.Context) -> Any:
        try:
            return super().invoke(ctx)
        except click.exceptions.Exit:
            raise
        except (ApplicationError, ValueError, OSError, RuntimeError) as exc:
            raise click.ClickException(str(exc)) from exc


def _state(ctx: click.Context) -> CliState:
    value = ctx.find_root().obj
    if not isinstance(value, CliState):
        raise RuntimeError("CLI state is not initialized")
    return value


def _container(state: CliState, *, shadow: bool = False) -> CoreContainer:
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
    agents = None
    analyst = None
    if state.settings.agents.enabled:
        agents = create_planner(state.settings.agents, SystemClock(), shadow=shadow)
        analyst = PydanticAIAnalyst(state.settings.agents)
    return postgres_web(
        dsn,
        state.settings.artifact_root,
        state.settings.vault_root,
        SystemClock(),
        transport=transport,
        sandbox_proxy_image=state.settings.sandbox_proxy_image,
        firecracker=firecracker,
        mailbox=mailbox,
        registration_browser=PlaywrightBrowserEngine() if mailbox is not None else None,
        email_domain=state.settings.mailbox.email_domain,
        agents=agents,
        analyst=analyst,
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
    return await Client.connect(state.settings.temporal.address, namespace=state.settings.temporal.namespace)


@click.group(cls=GreenblastGroup)
@click.version_option(__version__, prog_name="dnoscanner")
@click.option("--workspace", type=UUID, envvar="DNOSCANNER_WORKSPACE")
@click.option("--engagement", type=UUID, envvar="DNOSCANNER_ENGAGEMENT")
@click.option("--json", "json_output", is_flag=True)
@click.pass_context
def cli(ctx: click.Context, workspace: UUID | None, engagement: UUID | None, json_output: bool) -> None:
    ctx.obj = CliState(get_settings(), workspace, engagement, json_output)


@cli.command()
def doctor() -> None:
    click.echo("DnoScanner runtime is ready")


@cli.group()
def workspace() -> None:
    pass


@workspace.command("create")
@click.argument("name")
@click.pass_context
def workspace_create(ctx: click.Context, name: str) -> None:
    core = _container(_state(ctx))
    result = asyncio.run(core.engagements.create_workspace(name, actor="operator", correlation_id=uuid4()))
    _emit(ctx, result, summary=str(result.id))


@cli.group()
def engagement() -> None:
    pass


@engagement.command("create")
@click.argument("config", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.pass_context
def engagement_create(ctx: click.Context, config: Path) -> None:
    state = _state(ctx)
    if state.workspace is None:
        raise click.UsageError("--workspace is required")
    loaded = load_config(config)
    networks = tuple(ipaddress.ip_network(value) for value in loaded.allowed_cidrs)
    tcp_targets = []
    for value in loaded.tcp_targets:
        parsed = urlsplit(f"//{value}")
        assert parsed.hostname is not None and parsed.port is not None
        tcp_targets.append(TcpTarget(parsed.hostname, parsed.port))
    scope = Scope(
        version=1,
        authorization_confirmed=loaded.authorization_confirmed,
        origins=tuple(Origin.parse(value) for value in loaded.web_targets),
        tcp_targets=tuple(tcp_targets),
        networks=networks,
    )
    core = _container(state)
    result = asyncio.run(
        core.engagements.create_engagement(
            WorkspaceId(state.workspace),
            loaded.engagement,
            scope,
            (Goal.create("Web assessment", "Fresh replay evidence for selected coverage cells"),),
            actor="operator",
            correlation_id=uuid4(),
        )
    )
    _emit(ctx, result, summary=str(result.id))


@engagement.command("start")
@click.pass_context
def engagement_start(ctx: click.Context) -> None:
    state = _state(ctx)
    workspace_id, engagement_id = _ids(state)
    core = _container(state)

    async def run() -> Engagement:
        current = await core.engagements.get(workspace_id, engagement_id)
        if current.state == EngagementState.DRAFT:
            current = await core.engagements.mark_ready(
                workspace_id, engagement_id, current.version, actor="operator", correlation_id=uuid4()
            )
        if current.state == EngagementState.READY:
            current = await core.engagements.start(
                workspace_id, engagement_id, current.version, actor="operator", correlation_id=uuid4()
            )
        return current

    result = asyncio.run(run())
    _emit(ctx, result, summary=f"{result.id} {result.state.value}")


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
        runner = TemporalFreehandRunner(client, state.settings.temporal.task_queue, core.uow_factory, core.artifacts)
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


@cli.group("eval")
def evaluation() -> None:
    pass


@evaluation.command("compare")
@click.option("--freehand", "freehand_path", type=click.Path(exists=True, path_type=Path), required=True)
@click.option("--planning", "planning_path", type=click.Path(exists=True, path_type=Path), required=True)
@click.pass_context
def evaluation_compare(ctx: click.Context, freehand_path: Path, planning_path: Path) -> None:
    report = compare_agent_modes(
        FreehandResult.model_validate_json(freehand_path.read_bytes()),
        PlanningResult.model_validate_json(planning_path.read_bytes()),
    )
    _emit(ctx, report)


@evaluation.command("compact")
@click.argument("context_path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--output", type=click.Path(dir_okay=False, path_type=Path))
@click.pass_context
def evaluation_compact(ctx: click.Context, context_path: Path, output: Path | None) -> None:
    context = PlanningContext.model_validate_json(context_path.read_bytes())
    result = ContextCompactor().compact(context)
    if output is not None:
        output.write_text(result.context.model_dump_json(indent=2) + "\n", encoding="utf-8")
    _emit(ctx, result.metrics)


@cli.group()
def model() -> None:
    pass


@model.command("doctor")
@click.pass_context
def model_doctor(ctx: click.Context) -> None:
    config = _state(ctx).settings.agents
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
    result = asyncio.run(
        core.caido.export_finding(workspace_id, engagement_id, FindingId(finding_id), request_id)
    )
    _emit(ctx, result)


@cli.group()
def plan() -> None:
    pass


@plan.command("round")
@click.option("--shadow", is_flag=True)
@click.option("--force", is_flag=True)
@click.pass_context
def plan_round(ctx: click.Context, shadow: bool, force: bool) -> None:
    state = _state(ctx)
    workspace_id, engagement_id = _ids(state)
    core = _container(state, shadow=shadow)
    result = asyncio.run(
        core.planning.run_round(
            workspace_id,
            engagement_id,
            signals=PlanningSignals(force=force),
            actor="operator" if not shadow else "shadow-planner",
            correlation_id=uuid4(),
        )
    )
    _emit(ctx, result)


@cli.group()
def budget() -> None:
    pass


@budget.command("create")
@click.option("--requests", type=click.IntRange(1, 100_000), default=120)
@click.pass_context
def budget_create(ctx: click.Context, requests: int) -> None:
    state = _state(ctx)
    workspace_id, engagement_id = _ids(state)
    core = _container(state)
    result = asyncio.run(
        core.actions.create_budget(
            workspace_id,
            engagement_id,
            Usage(requests=requests),
            actor="operator",
            correlation_id=uuid4(),
        )
    )
    _emit(ctx, result, summary=str(result.id))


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
    assert core.har_import is not None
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
    assert core.storage_states is not None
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
    idempotency_key: str | None,
    wait: bool,
) -> None:
    state = _state(ctx)
    workspace_id, engagement_id = _ids(state)
    core = _container(state)
    replay_service = core.replay
    assert replay_service is not None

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


@cli.group()
def action() -> None:
    pass


@action.command("approve")
@click.argument("action_id", type=UUID)
@click.pass_context
def action_approve(ctx: click.Context, action_id: UUID) -> None:
    asyncio.run(_action_decision(ctx, action_id, approve=True))


@action.command("deny")
@click.argument("action_id", type=UUID)
@click.pass_context
def action_deny(ctx: click.Context, action_id: UUID) -> None:
    asyncio.run(_action_decision(ctx, action_id, approve=False))


async def _action_decision(ctx: click.Context, action_id: UUID, *, approve: bool) -> None:
    state = _state(ctx)
    client = await _temporal_client(state)
    handle = client.get_workflow_handle(f"intent-{action_id}")
    if approve:
        result = await handle.execute_update(IntentWorkflow.approve, "operator")
    else:
        result = await handle.execute_update(IntentWorkflow.deny, "operator")
    _emit(ctx, result, summary=result.detail)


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
    assert core.traffic is not None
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
    assert core.traffic is not None
    result = asyncio.run(core.traffic.get(WorkspaceId(state.workspace), TrafficExchangeId(exchange_id)))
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
    assert traffic_service is not None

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


@cli.group("domain-pack")
def domain_pack() -> None:
    pass


@domain_pack.command("install")
@click.argument("path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.pass_context
def domain_pack_install(ctx: click.Context, path: Path) -> None:
    state = _state(ctx)
    workspace_id, engagement_id = _ids(state)
    pack = TypeAdapter(DomainPack).validate_json(path.read_bytes())
    if pack.engagement_id != engagement_id:
        raise click.ClickException("Domain pack belongs to another engagement")
    result = asyncio.run(
        _container(state).domain_packs.install(
            workspace_id,
            pack,
            actor="operator",
            correlation_id=uuid4(),
        )
    )
    _emit(ctx, result)


@cli.group()
def bpg() -> None:
    pass


@bpg.command("show")
@click.pass_context
def bpg_show(ctx: click.Context) -> None:
    state = _state(ctx)
    workspace_id, engagement_id = _ids(state)
    result = asyncio.run(_container(state).domain_packs.graph(workspace_id, engagement_id))
    _emit(ctx, result)


@cli.group()
def knowledge() -> None:
    pass


@knowledge.group()
def sources() -> None:
    pass


@sources.command("add")
@click.argument("path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.pass_context
def knowledge_source_add(ctx: click.Context, path: Path) -> None:
    state = _state(ctx)
    if state.workspace is None:
        raise click.UsageError("--workspace is required")
    value = yaml.safe_load(path.read_text())
    if not isinstance(value, dict):
        raise click.ClickException("Knowledge source config must be an object")
    config = dict(value.get("config", {}))
    core = _container(state)
    vault = core.vault
    assert vault is not None
    workspace_id = WorkspaceId(state.workspace)

    async def execute() -> SourceResult:
        if "dsn" in config:
            reference = await vault.create(EngagementId(workspace_id), str(config.pop("dsn")).encode())
            config["dsn_ref"] = TypeAdapter(SecretRef).dump_python(reference, mode="json")
        if "api_key" in config:
            reference = await vault.create(EngagementId(workspace_id), str(config.pop("api_key")).encode())
            config["api_key_ref"] = TypeAdapter(SecretRef).dump_python(reference, mode="json")
        return await core.knowledge.register_source(
            workspace_id,
            str(value["name"]),
            KnowledgeSourceKind(value["kind"]),
            config,
            actor="operator",
            correlation_id=uuid4(),
        )

    _emit(ctx, asyncio.run(execute()))


@sources.command("doctor")
@click.pass_context
def knowledge_sources_doctor(ctx: click.Context) -> None:
    state = _state(ctx)
    if state.workspace is None:
        raise click.UsageError("--workspace is required")
    core = _container(state)
    result = asyncio.run(core.knowledge.doctor(WorkspaceId(state.workspace)))
    _emit(ctx, result)


@knowledge.command("import")
@click.argument("path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--source", "source_id", type=UUID, required=True)
@click.option("--title", required=True)
@click.option("--url", required=True)
@click.option("--namespace", default="public")
@click.option("--document-type", default="report")
@click.pass_context
def knowledge_import(
    ctx: click.Context,
    path: Path,
    source_id: UUID,
    title: str,
    url: str,
    namespace: str,
    document_type: str,
) -> None:
    state = _state(ctx)
    if state.workspace is None:
        raise click.UsageError("--workspace is required")
    result = asyncio.run(
        _container(state).knowledge.import_document(
            WorkspaceId(state.workspace),
            KnowledgeSourceId(source_id),
            title,
            url,
            path.read_bytes(),
            namespace=namespace,
            document_type=document_type,
            actor="operator",
            correlation_id=uuid4(),
        )
    )
    _emit(ctx, result)


@knowledge.command("search")
@click.argument("query")
@click.option("--source", "source_id", type=UUID)
@click.option("--namespace", default="public")
@click.option("--limit", type=click.IntRange(1, 50), default=10)
@click.pass_context
def knowledge_search(
    ctx: click.Context,
    query: str,
    source_id: UUID | None,
    namespace: str,
    limit: int,
) -> None:
    state = _state(ctx)
    if state.workspace is None:
        raise click.UsageError("--workspace is required")
    result = asyncio.run(
        _container(state).knowledge.search(
            WorkspaceId(state.workspace),
            query,
            source_id=KnowledgeSourceId(source_id) if source_id is not None else None,
            namespace=namespace,
            limit=limit,
        )
    )
    _emit(ctx, result)


@knowledge.command("inspect")
@click.argument("document_id", type=UUID)
@click.pass_context
def knowledge_inspect(ctx: click.Context, document_id: UUID) -> None:
    state = _state(ctx)
    if state.workspace is None:
        raise click.UsageError("--workspace is required")
    result = asyncio.run(_container(state).knowledge.inspect(WorkspaceId(state.workspace), DocumentId(document_id)))
    _emit(ctx, result)


@knowledge.command("hypothesize")
@click.argument("document_id", type=UUID)
@click.option("--statement", required=True)
@click.option("--asset", "assets", type=UUID, multiple=True, required=True)
@click.option("--role", required=True)
@click.option("--risk", required=True)
@click.option("--action", required=True)
@click.option("--experiment", required=True)
@click.option("--success", required=True)
@click.option("--falsify", required=True)
@click.pass_context
def knowledge_hypothesize(
    ctx: click.Context,
    document_id: UUID,
    statement: str,
    assets: tuple[UUID, ...],
    role: str,
    risk: str,
    action: str,
    experiment: str,
    success: str,
    falsify: str,
) -> None:
    state = _state(ctx)
    workspace_id, engagement_id = _ids(state)
    result = asyncio.run(
        _container(state).knowledge.create_hypothesis(
            workspace_id,
            engagement_id,
            DocumentId(document_id),
            statement=statement,
            asset_ids=tuple(AssetId(item) for item in assets),
            role=role,
            risk_area=risk,
            action_class=action,
            minimal_experiment=experiment,
            success_criteria=success,
            falsification_criteria=falsify,
            actor="operator",
            correlation_id=uuid4(),
        )
    )
    _emit(ctx, result)


@cli.group()
def finding() -> None:
    pass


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
@click.option("--output", type=click.Path(file_okay=False, path_type=Path), default=Path("."))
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


@cli.group()
def brief() -> None:
    pass


@brief.command("run")
@click.pass_context
def brief_run(ctx: click.Context) -> None:
    state = _state(ctx)
    workspace_id, engagement_id = _ids(state)
    result = asyncio.run(core_analyst(state).run(workspace_id, engagement_id, actor="operator", correlation_id=uuid4()))
    _emit(ctx, result)


@brief.command("show")
@click.pass_context
def brief_show(ctx: click.Context) -> None:
    state = _state(ctx)
    workspace_id, engagement_id = _ids(state)
    result = asyncio.run(core_analyst(state).get(workspace_id, engagement_id))
    _emit(ctx, result)


@brief.command("annotate")
@click.argument("text")
@click.pass_context
def brief_annotate(ctx: click.Context, text: str) -> None:
    state = _state(ctx)
    workspace_id, engagement_id = _ids(state)
    result = asyncio.run(
        core_analyst(state).annotate(
            workspace_id,
            engagement_id,
            text,
            actor="operator",
            correlation_id=uuid4(),
        )
    )
    _emit(ctx, result)


@cli.group()
def threat_model() -> None:
    pass


@threat_model.command("show")
@click.pass_context
def threat_model_show(ctx: click.Context) -> None:
    state = _state(ctx)
    workspace_id, engagement_id = _ids(state)
    brief = asyncio.run(core_analyst(state).get(workspace_id, engagement_id))
    _emit(ctx, {"abuse_cases": brief.abuse_cases, "unknowns": brief.unknowns})


@cli.group()
def research() -> None:
    pass


@research.command("queue")
@click.pass_context
def research_queue(ctx: click.Context) -> None:
    state = _state(ctx)
    workspace_id, engagement_id = _ids(state)
    brief = asyncio.run(core_analyst(state).get(workspace_id, engagement_id))
    _emit(ctx, brief.research_queue)


def core_analyst(state: CliState) -> EngagementAnalystService:
    return _container(state).analyst


@cli.group()
def run() -> None:
    pass


@run.command("once")
@click.option("--budget", "budget_id", type=UUID)
@click.pass_context
def run_once(ctx: click.Context, budget_id: UUID | None) -> None:
    state = _state(ctx)
    workspace_id, engagement_id = _ids(state)
    core = _container(state)
    input = AutonomousWorkflowInput(
        workspace_id=workspace_id,
        engagement_id=engagement_id,
        budget_id=BudgetId(budget_id) if budget_id is not None else None,
    )

    async def execute() -> dict[str, object]:
        result = await core.autonomous.round(input, actor="operator", correlation_id=uuid4())
        client = await _temporal_client(state)
        outcomes = []
        completions = []
        for submission in result.submissions:
            handle = await client.start_workflow(
                IntentWorkflow.run,
                submission,
                id=f"intent-{submission.action.id}",
                task_queue=state.settings.temporal.task_queue,
            )
            outcome = await handle.result()
            outcomes.append(outcome.model_dump(mode="json"))
            completions.append(IntentCompletion(intent_id=submission.action.intent_id, state=outcome.state))
        await core.autonomous.complete_intents(
            input,
            tuple(completions),
            actor="operator",
            correlation_id=uuid4(),
        )
        return {"round": result, "outcomes": outcomes}

    _emit(ctx, asyncio.run(execute()))


@run.command("auto")
@click.option("--budget", "budget_id", type=UUID)
@click.option("--interval", type=click.IntRange(1, 3600), default=5)
@click.option("--max-rounds", type=click.IntRange(1, 10_000), default=100)
@click.pass_context
def run_auto(ctx: click.Context, budget_id: UUID | None, interval: int, max_rounds: int) -> None:
    state = _state(ctx)
    workspace_id, engagement_id = _ids(state)
    input = AutonomousWorkflowInput(
        workspace_id=workspace_id,
        engagement_id=engagement_id,
        budget_id=BudgetId(budget_id) if budget_id is not None else None,
        round_interval_seconds=interval,
        max_rounds=max_rounds,
    )

    async def execute() -> dict[str, str]:
        client = await _temporal_client(state)
        workflow_id = f"autonomous-{engagement_id}"
        await client.start_workflow(
            AutonomousWorkflow.run,
            input,
            id=workflow_id,
            task_queue=state.settings.temporal.task_queue,
        )
        return {"workflow_id": workflow_id}

    _emit(ctx, asyncio.run(execute()))


@run.command("pause")
@click.pass_context
def run_pause(ctx: click.Context) -> None:
    asyncio.run(_run_control(ctx, AutonomousControl.PAUSE))


@run.command("resume")
@click.pass_context
def run_resume(ctx: click.Context) -> None:
    asyncio.run(_run_control(ctx, AutonomousControl.RESUME))


@run.command("abort")
@click.pass_context
def run_abort(ctx: click.Context) -> None:
    asyncio.run(_run_control(ctx, AutonomousControl.ABORT))


@run.command("watch")
@click.option("--after", type=click.IntRange(0), default=0)
@click.option("--interval", type=click.FloatRange(0.1, 60), default=1.0)
@click.option("--once", is_flag=True, help="Emit one snapshot without starting the TUI")
@click.pass_context
def run_watch(ctx: click.Context, after: int, interval: float, once: bool) -> None:
    state = _state(ctx)
    workspace_id, engagement_id = _ids(state)
    core = _container(state)
    if once:
        snapshot = asyncio.run(core.watch.poll(workspace_id, engagement_id, after=after))
        _emit(ctx, snapshot)
        return

    async def execute() -> None:
        from .infrastructure.temporal.control import TemporalWatchControl
        from .infrastructure.textual.watch import WatchApp

        client = await _temporal_client(state)
        app = WatchApp(
            core.watch,
            workspace_id,
            engagement_id,
            control=TemporalWatchControl(client, engagement_id),
            interval=interval,
            after=after,
        )
        await app.run_async()

    asyncio.run(execute())


async def _run_control(ctx: click.Context, operation: AutonomousControl) -> None:
    state = _state(ctx)
    _, engagement_id = _ids(state)
    client = await _temporal_client(state)
    handle = client.get_workflow_handle(f"autonomous-{engagement_id}")
    match operation:
        case AutonomousControl.PAUSE:
            result = await handle.execute_update(AutonomousWorkflow.pause)
        case AutonomousControl.RESUME:
            result = await handle.execute_update(AutonomousWorkflow.resume)
        case AutonomousControl.ABORT:
            result = await handle.execute_update(AutonomousWorkflow.abort)
        case _:
            raise ValueError(f"Unsupported autonomous control: {operation}")
    _emit(ctx, result)


@cli.group()
def register() -> None:
    pass


@register.command("run")
@click.argument("url")
@click.option("--budget", "budget_id", type=UUID, required=True)
@click.option("--role", required=True)
@click.option("--timeout", type=click.FloatRange(1, 3600), default=300)
@click.option("--wait", is_flag=True)
@click.pass_context
def register_run(ctx: click.Context, url: str, budget_id: UUID, role: str, timeout: float, wait: bool) -> None:
    state = _state(ctx)
    workspace_id, engagement_id = _ids(state)
    core = _container(state)

    async def execute() -> dict[str, object]:
        submission = await core.registration.create(
            workspace_id,
            engagement_id,
            BudgetId(budget_id),
            url,
            role=role,
            timeout_seconds=timeout,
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
            "approval_required": True,
        }
        if wait:
            result = await handle.result()
            output["result"] = result.model_dump(mode="json")
        return output

    _emit(ctx, asyncio.run(execute()))


@cli.group()
def sandbox() -> None:
    pass


@sandbox.command("doctor")
@click.pass_context
def sandbox_doctor(ctx: click.Context) -> None:
    state = _state(ctx)
    core = _container(state)
    providers = core.sandbox_providers or {}
    if SandboxBackend.FIRECRACKER not in providers:
        _emit(
            ctx,
            {
                "backend": SandboxBackend.FIRECRACKER.value,
                "available": False,
                "detail": "Firecracker is not configured",
            },
        )

    async def run() -> list[dict[str, object]]:
        result: list[dict[str, object]] = []
        for backend, provider in providers.items():
            health = await provider.health()
            result.append(
                {
                    "backend": backend.value,
                    "available": health.available,
                    "detail": health.detail,
                    "capabilities": provider.capabilities().model_dump(mode="json"),
                }
            )
        return result

    _emit(ctx, asyncio.run(run()))


@sandbox.command("run")
@click.argument("image_digest")
@click.argument("command", nargs=-1, required=True)
@click.option("--budget", "budget_id", type=UUID, required=True)
@click.option("--backend", type=click.Choice([item.value for item in SandboxBackend]), default="docker")
@click.option("--input-artifact", "input_artifacts", type=UUID, multiple=True)
@click.option("--secret", "secrets", multiple=True, help="Secret reference in id:version format")
@click.option("--timeout", "timeout_seconds", type=click.FloatRange(1, 3600), default=30)
@click.option("--network", type=click.Choice(["none", "scoped"]), default="none")
@click.option("--max-network-requests", type=click.IntRange(1, 10_000), default=100)
@click.option("--network-rps", type=click.FloatRange(0.01, 120), default=2.0)
@click.option("--idempotency-key")
@click.pass_context
def sandbox_run(
    ctx: click.Context,
    image_digest: str,
    command: tuple[str, ...],
    budget_id: UUID,
    backend: str,
    input_artifacts: tuple[UUID, ...],
    secrets: tuple[str, ...],
    timeout_seconds: float,
    network: str,
    max_network_requests: int,
    network_rps: float,
    idempotency_key: str | None,
) -> None:
    state = _state(ctx)
    workspace_id, engagement_id = _ids(state)
    core = _container(state)
    sandbox_service = core.sandbox
    assert sandbox_service is not None
    secret_refs = []
    for value in secrets:
        identifier, separator, version = value.rpartition(":")
        if not separator:
            raise click.UsageError("Secret reference must use id:version")
        secret_refs.append(SecretRef(identifier, engagement_id, int(version)))

    async def run() -> dict[str, object]:
        submission = await sandbox_service.run(
            workspace_id,
            engagement_id,
            BudgetId(budget_id),
            backend=SandboxBackend(backend),
            image_digest=image_digest,
            command=command,
            input_artifact_ids=tuple(ArtifactId(item) for item in input_artifacts),
            secret_refs=tuple(secret_refs),
            network=NetworkProfile(
                mode=network,
                max_requests=max_network_requests,
                requests_per_second=network_rps,
            ),
            timeout_seconds=timeout_seconds,
            idempotency_key=idempotency_key,
        )
        client = await _temporal_client(state)
        await client.start_workflow(
            IntentWorkflow.run,
            submission.input,
            id=submission.workflow_id,
            task_queue=state.settings.temporal.task_queue,
        )
        return {
            "workflow_id": submission.workflow_id,
            "action_id": str(submission.input.action.id),
            "approval_required": True,
            "duplicate": submission.duplicate,
        }

    result = asyncio.run(run())
    _emit(ctx, result, summary=f"{result['workflow_id']} action={result['action_id']} approval=required")


@cli.group()
def browser() -> None:
    pass


@browser.command("capture")
@click.argument("url")
@click.option("--budget", "budget_id", type=UUID, required=True)
@click.option("--role", required=True)
@click.option("--full-page/--no-full-page", default=True)
@click.option("--trace", is_flag=True)
@click.option("--timeout", "timeout_seconds", type=click.FloatRange(1, 120), default=30)
@click.option("--max-requests", type=click.IntRange(1, 1000), default=50)
@click.option(
    "--evidence-role", type=click.Choice([item.value for item in EvidenceRole]), default=EvidenceRole.CONTEXT.value
)
@click.option("--idempotency-key")
@click.option("--wait", is_flag=True)
@click.pass_context
def browser_capture(
    ctx: click.Context,
    url: str,
    budget_id: UUID,
    role: str,
    full_page: bool,
    trace: bool,
    timeout_seconds: float,
    max_requests: int,
    evidence_role: str,
    idempotency_key: str | None,
    wait: bool,
) -> None:
    state = _state(ctx)
    workspace_id, engagement_id = _ids(state)
    core = _container(state)
    browser_service = core.browser
    assert browser_service is not None

    async def run() -> dict[str, object]:
        submission = await browser_service.capture(
            workspace_id,
            engagement_id,
            BudgetId(budget_id),
            url,
            role=role,
            full_page=full_page,
            trace=trace,
            timeout_seconds=timeout_seconds,
            max_requests=max_requests,
            evidence_role=EvidenceRole(evidence_role),
            idempotency_key=idempotency_key,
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


@cli.group()
def web() -> None:
    pass


@web.command("analyze-js")
@click.argument("path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--url", "source_url", required=True)
@click.option("--role", required=True)
@click.option("--source-map", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.pass_context
def web_analyze_js(
    ctx: click.Context,
    path: Path,
    source_url: str,
    role: str,
    source_map: Path | None,
) -> None:
    state = _state(ctx)
    workspace_id, engagement_id = _ids(state)
    core = _container(state)
    web_surface = core.web_surface
    assert web_surface is not None
    with path.open("rb") as stream:
        payload = stream.read(state.settings.javascript_max_bytes + 1)
    if source_map is None:
        map_payload = None
    else:
        with source_map.open("rb") as stream:
            map_payload = stream.read(state.settings.javascript_max_bytes + 1)
    result = asyncio.run(
        web_surface.analyze(
            workspace_id,
            engagement_id,
            payload,
            source_url=source_url,
            role=role,
            source_map=map_payload,
            actor="operator",
            correlation_id=uuid4(),
        )
    )
    _emit(ctx, result, summary=f"{result.import_id} templates={len(result.request_template_ids)}")


@cli.group()
def worker() -> None:
    pass


@worker.command("run")
@click.pass_context
def worker_run(ctx: click.Context) -> None:
    state = _state(ctx)
    core = _container(state)

    async def run() -> None:
        client = await _temporal_client(state)
        async with Worker(
            client,
            task_queue=state.settings.temporal.task_queue,
            workflows=list(core.workflows()),
            activities=list(core.activity_handlers()),
        ):
            await asyncio.Event().wait()

    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(run())


def main() -> None:
    cli()
