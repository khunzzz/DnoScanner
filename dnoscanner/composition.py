from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from pathlib import Path

from psycopg_pool import AsyncConnectionPool

from dnoscanner.application.actions import ActionService
from dnoscanner.application.analyst import EngagementAnalystService
from dnoscanner.application.autonomous import AutonomousService
from dnoscanner.application.backup import BackupService
from dnoscanner.application.browser import BrowserService
from dnoscanner.application.caido import CaidoService
from dnoscanner.application.context import ContextCompiler
from dnoscanner.application.domain_packs import DomainPackService
from dnoscanner.application.engagements import EngagementService
from dnoscanner.application.evidence import EvidenceService
from dnoscanner.application.extensions import ExtensionRegistry
from dnoscanner.application.findings import FindingService
from dnoscanner.application.har import HarImportService
from dnoscanner.application.identity import IdentityFactory
from dnoscanner.application.knowledge import KnowledgeService
from dnoscanner.application.manual import InterceptService
from dnoscanner.application.observations import ObservationService
from dnoscanner.application.oob import OOBService
from dnoscanner.application.planning import PlanningService
from dnoscanner.application.publications import ExtensionPublicationService
from dnoscanner.application.registration import RegistrationService
from dnoscanner.application.replay import ReplayService
from dnoscanner.application.reporting import ReportingService
from dnoscanner.application.retention import RetentionService
from dnoscanner.application.sandbox import SandboxService
from dnoscanner.application.sessions import SessionBroker, StorageStateService
from dnoscanner.application.severity import SeverityService
from dnoscanner.application.source import SourceService
from dnoscanner.application.source_queries import SourceQueryService
from dnoscanner.application.target_profile import TargetProfileService
from dnoscanner.application.tools import WorkspaceToolService
from dnoscanner.application.traffic import TrafficService
from dnoscanner.application.unit_of_work import UnitOfWork
from dnoscanner.application.validator import FindingValidator
from dnoscanner.application.verification import VerificationService
from dnoscanner.application.watch import WatchService
from dnoscanner.application.web_surface import WebSurfaceService
from dnoscanner.application.workers import WorkerRegistry
from dnoscanner.contracts.sandbox import SandboxBackend
from dnoscanner.domain.knowledge import KnowledgeSource
from dnoscanner.infrastructure.artifacts.local import LocalArtifactStore
from dnoscanner.infrastructure.browser.executor import PlaywrightBrowserExecutor
from dnoscanner.infrastructure.browser.sandbox import SandboxedBrowserEngine
from dnoscanner.infrastructure.execution.router import RoutedActionExecutor
from dnoscanner.infrastructure.extensions.checks import SandboxExtensionChecks
from dnoscanner.infrastructure.firecracker.provider import FirecrackerConfig
from dnoscanner.infrastructure.http.executor import HttpReplayExecutor
from dnoscanner.infrastructure.http.transport import HttpxTransport
from dnoscanner.infrastructure.importers.har import HarJsonParser
from dnoscanner.infrastructure.knowledge.factory import KnowledgeProviderFactory
from dnoscanner.infrastructure.persistence.memory import InMemoryState, InMemoryUnitOfWork
from dnoscanner.infrastructure.postgres.backup import PostgresBackupStore
from dnoscanner.infrastructure.postgres.pool import create_postgres_pool
from dnoscanner.infrastructure.postgres.repository import PostgresUnitOfWorkFactory
from dnoscanner.infrastructure.protocols.executor import ProtocolReplayExecutor
from dnoscanner.infrastructure.protocols.http import HttpxProtocolAdapter
from dnoscanner.infrastructure.protocols.sse import ServerSentEventsAdapter
from dnoscanner.infrastructure.protocols.websocket import WebSocketProtocolAdapter
from dnoscanner.infrastructure.rate_limits.memory import InMemoryRequestGate
from dnoscanner.infrastructure.rate_limits.postgres import PostgresRequestGate
from dnoscanner.infrastructure.registration.executor import RegistrationExecutor
from dnoscanner.infrastructure.sandbox.executor import SandboxExecutor
from dnoscanner.infrastructure.sandbox.factory import build_sandbox_providers
from dnoscanner.infrastructure.secrets.local import LocalSecretVault
from dnoscanner.infrastructure.secrets.memory import InMemorySecretVault
from dnoscanner.infrastructure.sessions.static import StaticSessionStrategy
from dnoscanner.infrastructure.source.local import LocalDirectorySourceProvider
from dnoscanner.infrastructure.source.python import PythonSourceAnalyzer
from dnoscanner.infrastructure.temporal.activities import CoreActivities
from dnoscanner.infrastructure.temporal.autonomous import AutonomousActivities, AutonomousWorkflow
from dnoscanner.infrastructure.temporal.engagement import EngagementWorkflow
from dnoscanner.infrastructure.temporal.verification import VerificationActivities, VerificationWorkflow
from dnoscanner.infrastructure.temporal.workflows import IntentWorkflow
from dnoscanner.infrastructure.tools.executor import GenericToolExecutor
from dnoscanner.infrastructure.web.javascript import TreeSitterJavaScriptAnalyzer
from dnoscanner.infrastructure.web.source_maps import JsonSourceMapParser
from dnoscanner.ports.agents import AgentRuntime, PlannerProposal, PlanningContext
from dnoscanner.ports.analyst import AnalystResult, AnalystRuntime
from dnoscanner.ports.artifacts import ArtifactStore
from dnoscanner.ports.browser import BrowserEngine
from dnoscanner.ports.caido import CaidoGateway
from dnoscanner.ports.clock import Clock
from dnoscanner.ports.execution import ActionExecutor
from dnoscanner.ports.extensions import ExtensionChecks
from dnoscanner.ports.http import HttpTransport
from dnoscanner.ports.knowledge import KnowledgeProvider
from dnoscanner.ports.mailbox import MailboxProvider
from dnoscanner.ports.rate_limits import RequestGate
from dnoscanner.ports.registration import RegistrationBrowser
from dnoscanner.ports.sandbox import SandboxProvider
from dnoscanner.ports.secrets import SecretVault
from dnoscanner.ports.sessions import SessionStrategy
from dnoscanner.ports.verifiers import VerificationContext, VerifierProposal, VerifierRuntime


class UnavailableAgent:
    async def plan(self, context: PlanningContext) -> PlannerProposal:
        raise RuntimeError("Agent runtime is not configured")


class UnavailableKnowledgeFactory:
    async def create(self, source: KnowledgeSource) -> KnowledgeProvider:
        raise RuntimeError("Knowledge providers require a configured secret vault")


class UnavailableAnalyst:
    async def analyze(self, context: PlanningContext) -> AnalystResult:
        raise RuntimeError("Analyst runtime is not configured")


class UnavailableVerifier:
    async def verify(self, context: VerificationContext) -> VerifierProposal:
        raise RuntimeError("Verifier runtime is not configured")


@dataclass(frozen=True, slots=True)
class CoreContainer:
    uow_factory: Callable[[], UnitOfWork]
    artifacts: ArtifactStore
    engagements: EngagementService
    actions: ActionService
    planning: PlanningService
    evidence: EvidenceService
    observations: ObservationService
    findings: FindingService
    verification: VerificationService
    core_activities: CoreActivities
    verification_activities: VerificationActivities
    analyst: EngagementAnalystService
    autonomous: AutonomousService
    autonomous_activities: AutonomousActivities
    severity: SeverityService
    reporting: ReportingService
    domain_packs: DomainPackService
    knowledge: KnowledgeService
    registration: RegistrationService
    watch: WatchService
    workers: WorkerRegistry
    oob: OOBService
    source: SourceService
    source_queries: SourceQueryService
    retention: RetentionService
    state: InMemoryState | None = None
    har_import: HarImportService | None = None
    storage_states: StorageStateService | None = None
    sessions: SessionBroker | None = None
    replay: ReplayService | None = None
    intercepts: InterceptService | None = None
    traffic: TrafficService | None = None
    web_surface: WebSurfaceService | None = None
    browser: BrowserService | None = None
    sandbox: SandboxService | None = None
    sandbox_providers: dict[SandboxBackend, SandboxProvider] | None = None
    vault: SecretVault | None = None
    caido: CaidoService | None = None
    publications: ExtensionPublicationService | None = None
    backup: BackupService | None = None
    workspace_tools: WorkspaceToolService | None = None
    target_profiles: TargetProfileService | None = None
    database_pool: AsyncConnectionPool | None = None

    async def close(self) -> None:
        if self.database_pool is not None:
            await self.database_pool.close()

    def activity_handlers(self) -> tuple[Callable[..., Awaitable[object]], ...]:
        activities = self.core_activities
        return (
            activities.prepare_action,
            activities.approve_action,
            activities.deny_action,
            activities.expire_approval,
            activities.cancel_action,
            activities.dispatch_action,
            activities.execute_action,
            activities.complete_action,
            activities.complete_intent,
            self.verification_activities.complete_verification,
            self.autonomous_activities.round,
            self.autonomous_activities.complete,
        )

    def workflows(self) -> tuple[type, ...]:
        return EngagementWorkflow, IntentWorkflow, VerificationWorkflow, AutonomousWorkflow


def build_core(
    uow_factory: Callable[[], UnitOfWork],
    artifacts: ArtifactStore,
    clock: Clock,
    executor: ActionExecutor,
    agents: AgentRuntime,
    verifier: VerifierRuntime,
    *,
    state: InMemoryState | None = None,
    shadow_mode: bool = False,
    analyst: AnalystRuntime | None = None,
    vault: SecretVault | None = None,
    database_pool: AsyncConnectionPool | None = None,
    action_kinds: tuple[str, ...] = (),
    extension_checks: ExtensionChecks | None = None,
) -> CoreContainer:
    actions = ActionService(uow_factory, clock)
    evidence = EvidenceService(uow_factory, artifacts, clock)
    verification = VerificationService(uow_factory, clock, FindingValidator(artifacts), verifier)
    target_profiles = TargetProfileService(uow_factory, clock, action_kinds)
    planning = PlanningService(
        uow_factory,
        clock,
        agents,
        artifacts=artifacts,
        shadow_mode=shadow_mode,
        action_kinds=action_kinds,
        target_profiles=target_profiles,
    )
    autonomous = AutonomousService(uow_factory, planning, verification, clock)
    return CoreContainer(
        uow_factory=uow_factory,
        artifacts=artifacts,
        engagements=EngagementService(uow_factory, clock),
        actions=actions,
        planning=planning,
        evidence=evidence,
        observations=ObservationService(uow_factory, clock),
        findings=FindingService(uow_factory, clock),
        verification=verification,
        core_activities=CoreActivities(actions, executor, clock),
        verification_activities=VerificationActivities(verification),
        analyst=EngagementAnalystService(
            uow_factory,
            analyst or UnavailableAnalyst(),
            ContextCompiler(artifacts),
            clock,
        ),
        autonomous=autonomous,
        autonomous_activities=AutonomousActivities(autonomous),
        severity=SeverityService(uow_factory, clock),
        reporting=ReportingService(uow_factory, artifacts, clock),
        domain_packs=DomainPackService(uow_factory, ObservationService(uow_factory, clock), clock),
        knowledge=KnowledgeService(
            uow_factory,
            KnowledgeProviderFactory(vault) if vault is not None else UnavailableKnowledgeFactory(),
            EvidenceService(uow_factory, artifacts, clock),
            clock,
        ),
        registration=RegistrationService(uow_factory, clock),
        watch=WatchService(uow_factory),
        workers=WorkerRegistry(uow_factory, clock),
        oob=OOBService(uow_factory, evidence, clock),
        source=SourceService(uow_factory, LocalDirectorySourceProvider(), PythonSourceAnalyzer(), evidence, clock),
        source_queries=SourceQueryService(uow_factory, artifacts, PythonSourceAnalyzer()),
        retention=RetentionService(uow_factory, artifacts, clock),
        workspace_tools=WorkspaceToolService(uow_factory, clock, extension_checks),
        target_profiles=target_profiles,
        state=state,
        database_pool=database_pool,
    )


def build_web_core(
    uow_factory: Callable[[], UnitOfWork],
    artifacts: ArtifactStore,
    vault: SecretVault,
    clock: Clock,
    gate: RequestGate,
    transport: HttpTransport,
    *,
    browser_engine: BrowserEngine | None = None,
    sandbox_providers: dict[SandboxBackend, SandboxProvider] | None = None,
    extension_backend: SandboxBackend = SandboxBackend.GVISOR,
    mailbox: MailboxProvider | None = None,
    registration_browser: RegistrationBrowser | None = None,
    email_domain: str = "test.local",
    shadow_mode: bool = False,
    agents: AgentRuntime | None = None,
    analyst: AnalystRuntime | None = None,
    verifier: VerifierRuntime | None = None,
    strategies: tuple[SessionStrategy, ...] = (StaticSessionStrategy(),),
    state: InMemoryState | None = None,
    caido_gateway: CaidoGateway | None = None,
    database_pool: AsyncConnectionPool | None = None,
) -> CoreContainer:
    evidence = EvidenceService(uow_factory, artifacts, clock)
    observations = ObservationService(uow_factory, clock)
    sessions = SessionBroker(uow_factory, vault, strategies, clock)
    traffic = TrafficService(uow_factory, observations, clock)
    http_executor = HttpReplayExecutor(
        uow_factory,
        vault,
        sessions,
        gate,
        transport,
        artifacts,
        evidence,
        observations,
        traffic,
        clock,
        proxy_chain=("caido",) if caido_gateway is not None else (),
    )
    routes: dict[str, ActionExecutor] = {
        "http.": http_executor,
        "protocol.": ProtocolReplayExecutor(
            http_executor,
            (
                HttpxProtocolAdapter(transport),
                ServerSentEventsAdapter(transport),
                WebSocketProtocolAdapter(),
            ),
        ),
    }
    if browser_engine is not None:
        routes["browser."] = PlaywrightBrowserExecutor(
            uow_factory,
            browser_engine,
            vault,
            sessions,
            evidence,
            observations,
            clock,
        )
    if sandbox_providers:
        sandbox_executor = SandboxExecutor(
            sandbox_providers,
            evidence,
            observations,
            uow_factory,
            clock,
        )
        routes["sandbox."] = sandbox_executor
        routes["tool."] = GenericToolExecutor(uow_factory, sandbox_executor, clock)
    if mailbox is not None and registration_browser is not None:
        identities = IdentityFactory(uow_factory, vault, mailbox, clock)
        routes["registration."] = RegistrationExecutor(
            uow_factory,
            identities,
            registration_browser,
            vault,
            mailbox,
            StorageStateService(uow_factory, vault, clock),
            evidence,
            observations,
            clock,
            email_domain=email_domain,
        )
    executor: ActionExecutor = RoutedActionExecutor(routes) if len(routes) > 1 else http_executor
    extension_checks = (
        SandboxExtensionChecks(sandbox_providers[extension_backend], extension_backend, clock)
        if sandbox_providers is not None and extension_backend in sandbox_providers
        else None
    )
    core = build_core(
        uow_factory,
        artifacts,
        clock,
        executor,
        agents or UnavailableAgent(),
        verifier or UnavailableVerifier(),
        state=state,
        shadow_mode=shadow_mode,
        analyst=analyst,
        vault=vault,
        database_pool=database_pool,
        action_kinds=(
            "http.request",
            "protocol.http2",
            "protocol.websocket",
            "protocol.sse",
            *(("browser.capture",) if browser_engine is not None else ()),
        ),
        extension_checks=extension_checks,
    )
    publications = None
    if extension_checks is not None:
        publications = ExtensionPublicationService(
            uow_factory,
            ExtensionRegistry(),
            extension_checks,
            clock,
        )
    replay = ReplayService(uow_factory, clock)
    return replace(
        core,
        har_import=HarImportService(
            uow_factory,
            HarJsonParser(),
            vault,
            artifacts,
            evidence,
            observations,
            clock,
        ),
        storage_states=StorageStateService(uow_factory, vault, clock),
        sessions=sessions,
        replay=replay,
        intercepts=InterceptService(uow_factory, replay, clock),
        traffic=traffic,
        web_surface=WebSurfaceService(
            uow_factory,
            TreeSitterJavaScriptAnalyzer(),
            JsonSourceMapParser(),
            vault,
            artifacts,
            evidence,
            observations,
            clock,
        ),
        browser=BrowserService(uow_factory, clock),
        sandbox=SandboxService(uow_factory, clock),
        sandbox_providers=sandbox_providers,
        vault=vault,
        caido=CaidoService(uow_factory, caido_gateway) if caido_gateway is not None else None,
        publications=publications,
    )


def in_memory_core(
    artifact_root: Path,
    clock: Clock,
    executor: ActionExecutor,
    agents: AgentRuntime,
    verifier: VerifierRuntime,
) -> CoreContainer:
    state = InMemoryState()
    return build_core(
        lambda: InMemoryUnitOfWork(state),
        LocalArtifactStore(artifact_root),
        clock,
        executor,
        agents,
        verifier,
        state=state,
    )


def in_memory_web(
    artifact_root: Path,
    clock: Clock,
    *,
    transport: HttpTransport,
    browser_engine: BrowserEngine | None = None,
    sandbox_providers: dict[SandboxBackend, SandboxProvider] | None = None,
    mailbox: MailboxProvider | None = None,
    registration_browser: RegistrationBrowser | None = None,
    email_domain: str = "test.local",
    shadow_mode: bool = False,
    agents: AgentRuntime | None = None,
    verifier: VerifierRuntime | None = None,
) -> CoreContainer:
    state = InMemoryState()
    return build_web_core(
        lambda: InMemoryUnitOfWork(state),
        LocalArtifactStore(artifact_root),
        InMemorySecretVault(),
        clock,
        InMemoryRequestGate(),
        transport,
        browser_engine=browser_engine,
        sandbox_providers=sandbox_providers,
        mailbox=mailbox,
        registration_browser=registration_browser,
        email_domain=email_domain,
        shadow_mode=shadow_mode,
        agents=agents,
        verifier=verifier,
        state=state,
    )


def postgres_core(
    dsn: str,
    artifact_root: Path,
    clock: Clock,
    executor: ActionExecutor,
    agents: AgentRuntime,
    verifier: VerifierRuntime,
) -> CoreContainer:
    pool = create_postgres_pool(dsn)
    artifacts = LocalArtifactStore(artifact_root)
    uow_factory = PostgresUnitOfWorkFactory(dsn, pool=pool)
    core = build_core(
        uow_factory,
        artifacts,
        clock,
        executor,
        agents,
        verifier,
        database_pool=pool,
    )
    return replace(
        core,
        backup=BackupService(uow_factory, PostgresBackupStore(dsn), artifacts, clock),
    )


def postgres_web(
    dsn: str,
    artifact_root: Path,
    vault_root: Path,
    clock: Clock,
    *,
    transport: HttpTransport | None = None,
    browser_engine: BrowserEngine | None = None,
    browser_image_digest: str | None = None,
    browser_backend: SandboxBackend = SandboxBackend.GVISOR,
    sandbox_proxy_image: str | None = None,
    firecracker: FirecrackerConfig | None = None,
    mailbox: MailboxProvider | None = None,
    registration_browser: RegistrationBrowser | None = None,
    email_domain: str = "test.local",
    agents: AgentRuntime | None = None,
    analyst: AnalystRuntime | None = None,
    verifier: VerifierRuntime | None = None,
    shadow_mode: bool = False,
    caido_gateway: CaidoGateway | None = None,
) -> CoreContainer:
    artifact_store = LocalArtifactStore(artifact_root)
    vault = LocalSecretVault(vault_root)
    providers = build_sandbox_providers(
        vault_root.parent / "sandbox",
        artifact_store,
        vault,
        proxy_image=sandbox_proxy_image,
        firecracker=firecracker,
    )
    if browser_engine is None and browser_image_digest is not None:
        browser_engine = SandboxedBrowserEngine(
            providers[browser_backend],
            artifact_store,
            vault,
            browser_image_digest,
        )
    pool = create_postgres_pool(dsn)
    uow_factory = PostgresUnitOfWorkFactory(dsn, pool=pool)
    core = build_web_core(
        uow_factory,
        artifact_store,
        vault,
        clock,
        PostgresRequestGate(dsn, pool=pool),
        transport if transport is not None else HttpxTransport(),
        browser_engine=browser_engine,
        mailbox=mailbox,
        registration_browser=registration_browser,
        email_domain=email_domain,
        sandbox_providers=providers,
        agents=agents,
        analyst=analyst,
        verifier=verifier,
        shadow_mode=shadow_mode,
        caido_gateway=caido_gateway,
        database_pool=pool,
    )
    return replace(
        core,
        backup=BackupService(
            uow_factory,
            PostgresBackupStore(dsn),
            artifact_store,
            clock,
            vault=vault,
        ),
    )
