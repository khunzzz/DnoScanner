from __future__ import annotations

from types import TracebackType
from typing import Protocol, Self

from dnoscanner.contracts.web import WebImportReceipt
from dnoscanner.domain.brief import EngagementBrief
from dnoscanner.domain.budget import BudgetAccount
from dnoscanner.domain.business import DomainPack
from dnoscanner.domain.coverage import CoverageRecord
from dnoscanner.domain.engagement import Engagement, Workspace
from dnoscanner.domain.evidence import ArtifactRef, Evidence
from dnoscanner.domain.execution import Action, Intent, Observation
from dnoscanner.domain.finding import Finding
from dnoscanner.domain.hypothesis import Hypothesis
from dnoscanner.domain.identity import TestIdentity
from dnoscanner.domain.knowledge import KnowledgeDocument, KnowledgeSource
from dnoscanner.domain.planning import PlanningState
from dnoscanner.domain.policy import ApprovalRequest
from dnoscanner.domain.verification import VerificationRun
from dnoscanner.ports.repositories import (
    AggregateRepository,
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
    artifacts: RecordRepository[ArtifactRef]
    evidence: AggregateRepository[Evidence]
    request_templates: RequestTemplateRepository
    traffic: TrafficRepository
    imports: ImportRepository
    web_imports: AggregateRepository[WebImportReceipt]
    graphs: GraphRepository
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
