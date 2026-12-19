from __future__ import annotations

from types import TracebackType
from typing import Protocol, Self

from dnoscanner.contracts.web import WebImportReceipt
from dnoscanner.domain.brief import EngagementBrief
from dnoscanner.domain.budget import BudgetAccount
from dnoscanner.domain.business import DomainPack
from dnoscanner.domain.coverage import CoverageRecord
from dnoscanner.domain.engagement import Engagement, Workspace
from dnoscanner.domain.evidence import Evidence
from dnoscanner.domain.execution import Action, Intent, Observation
from dnoscanner.domain.finding import Finding
from dnoscanner.domain.hypothesis import Hypothesis
from dnoscanner.domain.identity import TestIdentity
from dnoscanner.domain.knowledge import KnowledgeDocument, KnowledgeSource
from dnoscanner.domain.lifecycle import CleanupRecord
from dnoscanner.domain.manual import InterceptedRequest
from dnoscanner.domain.oob import OOBInteraction
from dnoscanner.domain.planning import PlanningState
from dnoscanner.domain.policy import ApprovalRequest
from dnoscanner.domain.publication import ExtensionPublication
from dnoscanner.domain.source import SourceSnapshot
from dnoscanner.domain.target import TargetProfile
from dnoscanner.domain.tools import ToolLock
from dnoscanner.domain.traffic import TrafficAnnotation
from dnoscanner.domain.verification import VerificationRun
from dnoscanner.domain.worker import WorkerRegistration
from dnoscanner.ports.repositories import (
    AggregateRepository,
    ArtifactRepository,
    EventLog,
    ExecutionRepository,
    GraphRepository,
    ImportRepository,
    RecordRepository,
    RequestTemplateRepository,
    SessionRepository,
    TrafficRepository,
)


class UnitOfWork(Protocol):
    workspaces: AggregateRepository[Workspace]
    engagements: AggregateRepository[Engagement]
    intents: AggregateRepository[Intent]
    hypotheses: AggregateRepository[Hypothesis]
    findings: AggregateRepository[Finding]
    verification_runs: AggregateRepository[VerificationRun]
    sessions: SessionRepository
    coverage: AggregateRepository[CoverageRecord]
    approvals: AggregateRepository[ApprovalRequest]
    budgets: AggregateRepository[BudgetAccount]
    briefs: AggregateRepository[EngagementBrief]
    domain_packs: AggregateRepository[DomainPack]
    knowledge_sources: AggregateRepository[KnowledgeSource]
    knowledge_documents: AggregateRepository[KnowledgeDocument]
    identities: AggregateRepository[TestIdentity]
    executions: ExecutionRepository
    planning: AggregateRepository[PlanningState]
    actions: RecordRepository[Action]
    observations: AggregateRepository[Observation]
    artifacts: ArtifactRepository
    evidence: AggregateRepository[Evidence]
    cleanups: AggregateRepository[CleanupRecord]
    intercepts: AggregateRepository[InterceptedRequest]
    request_templates: RequestTemplateRepository
    traffic: TrafficRepository
    traffic_annotations: AggregateRepository[TrafficAnnotation]
    imports: ImportRepository
    web_imports: AggregateRepository[WebImportReceipt]
    graphs: GraphRepository
    publications: AggregateRepository[ExtensionPublication]
    tool_locks: AggregateRepository[ToolLock]
    target_profiles: AggregateRepository[TargetProfile]
    source_snapshots: AggregateRepository[SourceSnapshot]
    oob_interactions: AggregateRepository[OOBInteraction]
    workers: AggregateRepository[WorkerRegistration]
    events: EventLog

    async def __aenter__(self) -> Self: ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None: ...

    async def commit(self) -> None: ...

    async def rollback(self) -> None: ...
