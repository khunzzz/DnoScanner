from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from pathlib import Path

from dnoscanner.application.actions import ActionService
from dnoscanner.application.analyst import EngagementAnalystService
from dnoscanner.application.autonomous import AutonomousService
from dnoscanner.application.browser import BrowserService
from dnoscanner.application.caido import CaidoService
from dnoscanner.application.context import ContextCompiler
from dnoscanner.application.domain_packs import DomainPackService
from dnoscanner.application.engagements import EngagementService
from dnoscanner.application.evidence import EvidenceService
from dnoscanner.application.findings import FindingService
from dnoscanner.application.har import HarImportService
from dnoscanner.application.identity import IdentityFactory
from dnoscanner.application.knowledge import KnowledgeService
from dnoscanner.application.observations import ObservationService
from dnoscanner.application.planning import PlanningService
from dnoscanner.application.registration import RegistrationService
from dnoscanner.application.replay import ReplayService
from dnoscanner.application.reporting import ReportingService
from dnoscanner.application.sandbox import SandboxService
from dnoscanner.application.sessions import SessionBroker, StorageStateService
from dnoscanner.application.severity import SeverityService
from dnoscanner.application.traffic import TrafficService
from dnoscanner.application.unit_of_work import UnitOfWork
from dnoscanner.application.validator import FindingValidator
from dnoscanner.application.verification import VerificationService
from dnoscanner.application.watch import WatchService
from dnoscanner.application.web_surface import WebSurfaceService
from dnoscanner.contracts.sandbox import SandboxBackend
from dnoscanner.domain.knowledge import KnowledgeSource
from dnoscanner.infrastructure.artifacts.local import LocalArtifactStore
from dnoscanner.infrastructure.browser.executor import PlaywrightBrowserExecutor
from dnoscanner.infrastructure.browser.playwright import PlaywrightBrowserEngine
from dnoscanner.infrastructure.execution.router import RoutedActionExecutor
from dnoscanner.infrastructure.firecracker.provider import FirecrackerConfig, FirecrackerSandboxProvider
from dnoscanner.infrastructure.http.executor import HttpReplayExecutor
from dnoscanner.infrastructure.http.transport import HttpxTransport
from dnoscanner.infrastructure.importers.har import HarJsonParser
from dnoscanner.infrastructure.knowledge.factory import KnowledgeProviderFactory
from dnoscanner.infrastructure.persistence.memory import InMemoryState, InMemoryUnitOfWork
from dnoscanner.infrastructure.postgres.repository import PostgresUnitOfWorkFactory
from dnoscanner.infrastructure.rate_limits.memory import InMemoryRequestGate
from dnoscanner.infrastructure.rate_limits.postgres import PostgresRequestGate
from dnoscanner.infrastructure.registration.executor import RegistrationExecutor
from dnoscanner.infrastructure.sandbox.docker import DockerSandboxProvider
from dnoscanner.infrastructure.sandbox.executor import SandboxExecutor
from dnoscanner.infrastructure.secrets.local import LocalSecretVault
from dnoscanner.infrastructure.secrets.memory import InMemorySecretVault
from dnoscanner.infrastructure.sessions.static import StaticSessionStrategy
from dnoscanner.infrastructure.temporal.activities import CoreActivities
from dnoscanner.infrastructure.temporal.autonomous import AutonomousActivities, AutonomousWorkflow
from dnoscanner.infrastructure.temporal.engagement import EngagementWorkflow
from dnoscanner.infrastructure.temporal.verification import VerificationActivities, VerificationWorkflow
from dnoscanner.infrastructure.temporal.workflows import IntentWorkflow
from dnoscanner.infrastructure.web.javascript import TreeSitterJavaScriptAnalyzer
from dnoscanner.infrastructure.web.source_maps import JsonSourceMapParser
from dnoscanner.ports.agents import AgentRuntime, PlannerProposal, PlanningContext
from dnoscanner.ports.analyst import AnalystResult, AnalystRuntime
from dnoscanner.ports.artifacts import ArtifactStore
from dnoscanner.ports.browser import BrowserEngine
from dnoscanner.ports.caido import CaidoGateway
from dnoscanner.ports.clock import Clock
from dnoscanner.ports.execution import ActionExecutor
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
    state: InMemoryState | None = None
    har_import: HarImportService | None = None
    storage_states: StorageStateService | None = None
    sessions: SessionBroker | None = None
    replay: ReplayService | None = None
    traffic: TrafficService | None = None
    web_surface: WebSurfaceService | None = None
    browser: BrowserService | None = None
    sandbox: SandboxService | None = None
    sandbox_providers: dict[SandboxBackend, SandboxProvider] | None = None
    vault: SecretVault | None = None
    caido: CaidoService | None = None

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
) -> CoreContainer:
    actions = ActionService(uow_factory, clock)
    verification = VerificationService(uow_factory, clock, FindingValidator(artifacts), verifier)
    planning = PlanningService(
        uow_factory,
        clock,
        agents,
        artifacts=artifacts,
        shadow_mode=shadow_mode,
    )
    autonomous = AutonomousService(uow_factory, planning, clock)
    return CoreContainer(
        uow_factory=uow_factory,
        artifacts=artifacts,
        engagements=EngagementService(uow_factory, clock),
        actions=actions,
        planning=planning,
        evidence=EvidenceService(uow_factory, artifacts, clock),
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
        state=state,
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
) -> CoreContainer:
    evidence = EvidenceService(uow_factory, artifacts, clock)
    observations = ObservationService(uow_factory, clock)
    sessions = SessionBroker(uow_factory, vault, strategies, clock)
    traffic = TrafficService(uow_factory)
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
    routes: dict[str, ActionExecutor] = {"http.": http_executor}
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
        routes["sandbox."] = SandboxExecutor(
            sandbox_providers,
            evidence,
            observations,
            uow_factory,
            clock,
        )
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
    )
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
        replay=ReplayService(uow_factory, clock),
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
    return build_core(
        PostgresUnitOfWorkFactory(dsn),
        LocalArtifactStore(artifact_root),
        clock,
        executor,
        agents,
        verifier,
    )


def postgres_web(
    dsn: str,
    artifact_root: Path,
    vault_root: Path,
    clock: Clock,
    *,
    transport: HttpTransport | None = None,
    browser_engine: BrowserEngine | None = None,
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
    sandbox_root = vault_root.parent / "sandbox"
    providers: dict[SandboxBackend, SandboxProvider] = {
        SandboxBackend.DOCKER: DockerSandboxProvider(
            sandbox_root, artifact_store, vault, proxy_image=sandbox_proxy_image
        ),
        SandboxBackend.GVISOR: DockerSandboxProvider(
            sandbox_root,
            artifact_store,
            vault,
            backend=SandboxBackend.GVISOR,
            runtime="runsc",
            proxy_image=sandbox_proxy_image,
        ),
    }
    if firecracker is not None:
        providers[SandboxBackend.FIRECRACKER] = FirecrackerSandboxProvider(
            vault_root.parent / "firecracker",
            firecracker,
            artifact_store,
            vault,
        )
    return build_web_core(
        PostgresUnitOfWorkFactory(dsn),
        artifact_store,
        vault,
        clock,
        PostgresRequestGate(dsn),
        transport if transport is not None else HttpxTransport(),
        browser_engine=browser_engine if browser_engine is not None else PlaywrightBrowserEngine(),
        mailbox=mailbox,
        registration_browser=registration_browser,
        email_domain=email_domain,
        sandbox_providers=providers,
        agents=agents,
        analyst=analyst,
        verifier=verifier,
        shadow_mode=shadow_mode,
        caido_gateway=caido_gateway,
    )
