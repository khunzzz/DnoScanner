from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import dataclass, field
from itertools import islice
from types import TracebackType
from typing import Protocol, TypeVar, cast
from uuid import UUID

from dnoscanner.application.errors import AggregateAlreadyExists, AggregateNotFound, OptimisticConcurrencyError
from dnoscanner.contracts.events import EventEnvelope
from dnoscanner.contracts.traffic import HarImportReceipt, RequestTemplate, TrafficExchange
from dnoscanner.contracts.web import WebImportReceipt
from dnoscanner.domain.brief import EngagementBrief
from dnoscanner.domain.budget import BudgetAccount
from dnoscanner.domain.business import DomainPack
from dnoscanner.domain.common import Fingerprint
from dnoscanner.domain.coverage import CoverageRecord
from dnoscanner.domain.engagement import Engagement, Origin, Workspace
from dnoscanner.domain.evidence import ArtifactRef, Evidence
from dnoscanner.domain.execution import Action, Intent, Observation
from dnoscanner.domain.finding import Finding
from dnoscanner.domain.graphs import DomainGraph, GraphKind
from dnoscanner.domain.hypothesis import Hypothesis
from dnoscanner.domain.identity import TestIdentity
from dnoscanner.domain.knowledge import KnowledgeDocument, KnowledgeSource
from dnoscanner.domain.ledger import ExecutionRecord
from dnoscanner.domain.lifecycle import CleanupRecord
from dnoscanner.domain.manual import InterceptedRequest
from dnoscanner.domain.oob import OOBInteraction
from dnoscanner.domain.planning import PlanningState
from dnoscanner.domain.policy import ApprovalRequest
from dnoscanner.domain.publication import ExtensionPublication
from dnoscanner.domain.session import Session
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
    EventRecord,
    ExecutionRepository,
    GraphRepository,
    ImportRepository,
    RecordRepository,
    RequestTemplateRepository,
    SessionRepository,
    TrafficRepository,
)


class RecordWithId(Protocol):
    @property
    def id(self) -> UUID: ...


class RecordWithVersion(Protocol):
    @property
    def version(self) -> int: ...


T = TypeVar("T", bound=RecordWithId)


@dataclass
class StoredRecord:
    workspace_id: UUID
    engagement_id: UUID | None
    value: object


@dataclass
class StoredGraph:
    workspace_id: UUID
    value: DomainGraph


@dataclass
class InMemoryState:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    records: dict[str, dict[UUID, StoredRecord]] = field(default_factory=dict)
    graphs: dict[tuple[UUID, GraphKind], StoredGraph] = field(default_factory=dict)
    events: list[EventEnvelope] = field(default_factory=list)
    outbox_pending: list[UUID] = field(default_factory=list)


class InMemoryRepository[T: RecordWithId]:
    def __init__(self, state: InMemoryState, aggregate_type: str, versioned: bool) -> None:
        self._state = state
        self._type = aggregate_type
        self._versioned = versioned
        self._records = state.records.setdefault(aggregate_type, {})

    async def get(self, workspace_id: UUID, aggregate_id: UUID) -> T | None:
        stored = self._records.get(aggregate_id)
        if stored is None or stored.workspace_id != workspace_id:
            return None
        return cast(T, stored.value)

    async def get_many(self, workspace_id: UUID, aggregate_ids: tuple[UUID, ...]) -> tuple[T, ...]:
        return tuple(
            cast(T, stored.value)
            for aggregate_id in aggregate_ids
            if (stored := self._records.get(aggregate_id)) is not None and stored.workspace_id == workspace_id
        )

    async def add(self, workspace_id: UUID, aggregate: T) -> None:
        aggregate_id = aggregate.id
        if aggregate_id in self._records:
            raise AggregateAlreadyExists(self._type, aggregate_id)
        engagement_id = cast(UUID | None, getattr(aggregate, "engagement_id", None))
        self._records[aggregate_id] = StoredRecord(workspace_id, engagement_id, aggregate)

    async def save(self, workspace_id: UUID, aggregate: T, expected_version: int) -> None:
        if not self._versioned:
            raise TypeError(f"{self._type} is immutable")
        aggregate_id = aggregate.id
        stored = self._records.get(aggregate_id)
        if stored is None or stored.workspace_id != workspace_id:
            raise AggregateNotFound(self._type, aggregate_id)
        current_version = cast(RecordWithVersion, stored.value).version
        new_version = cast(RecordWithVersion, aggregate).version
        if current_version != expected_version or new_version <= expected_version:
            raise OptimisticConcurrencyError(self._type, aggregate_id, expected_version)
        stored.value = aggregate

    async def list(self, workspace_id: UUID, engagement_id: UUID) -> tuple[T, ...]:
        return tuple(
            cast(T, stored.value)
            for stored in self._records.values()
            if stored.workspace_id == workspace_id
            and (
                stored.engagement_id == engagement_id
                or (stored.engagement_id is None and stored.workspace_id == engagement_id)
            )
        )


class InMemorySessionRepository(InMemoryRepository[Session]):
    def __init__(self, state: InMemoryState) -> None:
        super().__init__(state, "session", True)

    async def get_by_role_origin(
        self,
        workspace_id: UUID,
        engagement_id: UUID,
        role: str,
        origin: Origin,
    ) -> Session | None:
        for stored in self._records.values():
            session = cast(Session, stored.value)
            if (
                stored.workspace_id == workspace_id
                and stored.engagement_id == engagement_id
                and session.role == role
                and session.origin == origin
            ):
                return session
        return None


class InMemoryImportRepository(InMemoryRepository[HarImportReceipt]):
    def __init__(self, state: InMemoryState) -> None:
        super().__init__(state, "har_import", False)

    async def get_by_source(
        self,
        workspace_id: UUID,
        engagement_id: UUID,
        source_hash: Fingerprint,
    ) -> HarImportReceipt | None:
        for stored in self._records.values():
            receipt = cast(HarImportReceipt, stored.value)
            if (
                stored.workspace_id == workspace_id
                and stored.engagement_id == engagement_id
                and receipt.source_hash == source_hash
            ):
                return receipt
        return None


class InMemoryArtifactRepository(InMemoryRepository[ArtifactRef]):
    def __init__(self, state: InMemoryState) -> None:
        super().__init__(state, "artifact", False)

    async def list_by_hash(self, content_hash: Fingerprint) -> tuple[ArtifactRef, ...]:
        return tuple(
            cast(ArtifactRef, stored.value)
            for stored in self._records.values()
            if cast(ArtifactRef, stored.value).sha256 == content_hash
        )


class InMemoryRequestTemplateRepository(InMemoryRepository[RequestTemplate]):
    def __init__(self, state: InMemoryState) -> None:
        super().__init__(state, "request_template", False)


class InMemoryTrafficRepository(InMemoryRepository[TrafficExchange]):
    def __init__(self, state: InMemoryState) -> None:
        super().__init__(state, "traffic_exchange", False)


class InMemoryExecutionRepository(InMemoryRepository[ExecutionRecord]):
    def __init__(self, state: InMemoryState) -> None:
        super().__init__(state, "execution", True)

    async def get_by_idempotency(
        self,
        workspace_id: UUID,
        engagement_id: UUID,
        idempotency_key: str,
    ) -> ExecutionRecord | None:
        for stored in self._records.values():
            if stored.workspace_id != workspace_id or stored.engagement_id != engagement_id:
                continue
            execution = cast(ExecutionRecord, stored.value)
            if execution.idempotency_key == idempotency_key:
                return execution
        return None


class InMemoryGraphRepository:
    def __init__(self, state: InMemoryState) -> None:
        self._state = state

    async def list(self, workspace_id: UUID, engagement_id: UUID) -> tuple[DomainGraph, ...]:
        return tuple(
            stored.value
            for (stored_engagement_id, _), stored in self._state.graphs.items()
            if stored.workspace_id == workspace_id and stored_engagement_id == engagement_id
        )

    async def get(self, workspace_id: UUID, engagement_id: UUID, kind: GraphKind) -> DomainGraph | None:
        stored = self._state.graphs.get((engagement_id, kind))
        if stored is None or stored.workspace_id != workspace_id:
            return None
        return stored.value

    async def add(self, workspace_id: UUID, graph: DomainGraph) -> None:
        key = (graph.engagement_id, graph.kind)
        if key in self._state.graphs:
            raise AggregateAlreadyExists("graph", graph.engagement_id)
        self._state.graphs[key] = StoredGraph(workspace_id, graph)

    async def save(self, workspace_id: UUID, graph: DomainGraph, expected_version: int) -> None:
        key = (graph.engagement_id, graph.kind)
        stored = self._state.graphs.get(key)
        if stored is None or stored.workspace_id != workspace_id:
            raise AggregateNotFound("graph", graph.engagement_id)
        if stored.value.version != expected_version or graph.version <= expected_version:
            raise OptimisticConcurrencyError("graph", graph.engagement_id, expected_version)
        stored.value = graph


class InMemoryEventLog:
    def __init__(self, state: InMemoryState) -> None:
        self._state = state

    async def append(self, workspace_id: UUID, event: EventEnvelope) -> None:
        if event.workspace_id != workspace_id:
            raise ValueError("Event workspace does not match Unit of Work")
        if any(existing.event_id == event.event_id for existing in self._state.events):
            raise AggregateAlreadyExists("event", event.event_id)
        self._state.events.append(event)
        self._state.outbox_pending.append(event.event_id)

    async def list(self, workspace_id: UUID, engagement_id: UUID | None = None) -> tuple[EventEnvelope, ...]:
        return tuple(
            event
            for event in self._state.events
            if event.workspace_id == workspace_id and (engagement_id is None or event.engagement_id == engagement_id)
        )

    async def read(
        self,
        workspace_id: UUID,
        engagement_id: UUID | None = None,
        *,
        after: int = 0,
        limit: int = 100,
        event_types: tuple[str, ...] = (),
        role: str | None = None,
    ) -> tuple[EventRecord, ...]:
        if after < 0 or not 1 <= limit <= 1000:
            raise ValueError("Invalid event cursor or limit")
        records = (
            EventRecord(sequence, event)
            for sequence, event in enumerate(self._state.events, start=1)
            if sequence > after
            and event.workspace_id == workspace_id
            and (engagement_id is None or event.engagement_id == engagement_id)
            and (not event_types or event.event_type in event_types)
            and (role is None or event.payload.get("role") == role)
        )
        return tuple(islice(records, limit))


class InMemoryUnitOfWork:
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

    def __init__(self, state: InMemoryState) -> None:
        self._state = state
        self._snapshot: tuple[object, object, object, object] | None = None
        self._committed = False
        self._finished = False
        self.workspaces = InMemoryRepository[Workspace](state, "workspace", True)
        self.engagements = InMemoryRepository[Engagement](state, "engagement", True)
        self.intents = InMemoryRepository[Intent](state, "intent", True)
        self.hypotheses = InMemoryRepository[Hypothesis](state, "hypothesis", True)
        self.findings = InMemoryRepository[Finding](state, "finding", True)
        self.verification_runs = InMemoryRepository[VerificationRun](state, "verification_run", True)
        self.sessions = InMemorySessionRepository(state)
        self.coverage = InMemoryRepository[CoverageRecord](state, "coverage", True)
        self.approvals = InMemoryRepository[ApprovalRequest](state, "approval", True)
        self.budgets = InMemoryRepository[BudgetAccount](state, "budget", True)
        self.briefs = InMemoryRepository[EngagementBrief](state, "brief", True)
        self.domain_packs = InMemoryRepository[DomainPack](state, "domain_pack", True)
        self.knowledge_sources = InMemoryRepository[KnowledgeSource](state, "knowledge_source", True)
        self.knowledge_documents = InMemoryRepository[KnowledgeDocument](state, "knowledge_document", True)
        self.identities = InMemoryRepository[TestIdentity](state, "identity", True)
        self.executions = InMemoryExecutionRepository(state)
        self.planning = InMemoryRepository[PlanningState](state, "planning", True)
        self.actions = InMemoryRepository[Action](state, "action", False)
        self.observations = InMemoryRepository[Observation](state, "observation", False)
        self.artifacts: ArtifactRepository = InMemoryArtifactRepository(state)
        self.evidence = InMemoryRepository[Evidence](state, "evidence", False)
        self.cleanups = InMemoryRepository[CleanupRecord](state, "cleanup", True)
        self.intercepts = InMemoryRepository[InterceptedRequest](state, "intercept", True)
        self.request_templates = InMemoryRequestTemplateRepository(state)
        self.traffic = InMemoryTrafficRepository(state)
        self.traffic_annotations = InMemoryRepository[TrafficAnnotation](state, "traffic_annotation", False)
        self.imports = InMemoryImportRepository(state)
        self.web_imports = InMemoryRepository[WebImportReceipt](state, "web_import", False)
        self.graphs = InMemoryGraphRepository(state)
        self.publications = InMemoryRepository[ExtensionPublication](state, "extension_publication", True)
        self.tool_locks = InMemoryRepository[ToolLock](state, "tool_lock", False)
        self.target_profiles = InMemoryRepository[TargetProfile](state, "target_profile", True)
        self.source_snapshots = InMemoryRepository[SourceSnapshot](state, "source_snapshot", True)
        self.oob_interactions = InMemoryRepository[OOBInteraction](state, "oob_interaction", True)
        self.workers = InMemoryRepository[WorkerRegistration](state, "worker", True)
        self.events = InMemoryEventLog(state)

    async def __aenter__(self) -> InMemoryUnitOfWork:
        await self._state.lock.acquire()
        self._snapshot = (
            deepcopy(self._state.records),
            deepcopy(self._state.graphs),
            deepcopy(self._state.events),
            deepcopy(self._state.outbox_pending),
        )
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if not self._committed:
            await self.rollback()
        if not self._finished:
            self._finished = True
            self._state.lock.release()

    async def commit(self) -> None:
        self._committed = True

    async def rollback(self) -> None:
        if self._snapshot is None or self._finished:
            return
        records, graphs, events, outbox = self._snapshot
        self._state.records = cast(dict[str, dict[UUID, StoredRecord]], records)
        self._state.graphs = cast(dict[tuple[UUID, GraphKind], StoredGraph], graphs)
        self._state.events = cast(list[EventEnvelope], events)
        self._state.outbox_pending = cast(list[UUID], outbox)
        self._rebind_repositories()

    def _rebind_repositories(self) -> None:
        self.workspaces = InMemoryRepository[Workspace](self._state, "workspace", True)
        self.engagements = InMemoryRepository[Engagement](self._state, "engagement", True)
        self.intents = InMemoryRepository[Intent](self._state, "intent", True)
        self.hypotheses = InMemoryRepository[Hypothesis](self._state, "hypothesis", True)
        self.findings = InMemoryRepository[Finding](self._state, "finding", True)
        self.verification_runs = InMemoryRepository[VerificationRun](self._state, "verification_run", True)
        self.sessions = InMemorySessionRepository(self._state)
        self.coverage = InMemoryRepository[CoverageRecord](self._state, "coverage", True)
        self.approvals = InMemoryRepository[ApprovalRequest](self._state, "approval", True)
        self.budgets = InMemoryRepository[BudgetAccount](self._state, "budget", True)
        self.briefs = InMemoryRepository[EngagementBrief](self._state, "brief", True)
        self.domain_packs = InMemoryRepository[DomainPack](self._state, "domain_pack", True)
        self.knowledge_sources = InMemoryRepository[KnowledgeSource](self._state, "knowledge_source", True)
        self.knowledge_documents = InMemoryRepository[KnowledgeDocument](self._state, "knowledge_document", True)
        self.identities = InMemoryRepository[TestIdentity](self._state, "identity", True)
        self.executions = InMemoryExecutionRepository(self._state)
        self.planning = InMemoryRepository[PlanningState](self._state, "planning", True)
        self.actions = InMemoryRepository[Action](self._state, "action", False)
        self.observations = InMemoryRepository[Observation](self._state, "observation", False)
        self.artifacts = InMemoryArtifactRepository(self._state)
        self.evidence = InMemoryRepository[Evidence](self._state, "evidence", False)
        self.cleanups = InMemoryRepository[CleanupRecord](self._state, "cleanup", True)
        self.intercepts = InMemoryRepository[InterceptedRequest](self._state, "intercept", True)
        self.request_templates = InMemoryRequestTemplateRepository(self._state)
        self.traffic = InMemoryTrafficRepository(self._state)
        self.traffic_annotations = InMemoryRepository[TrafficAnnotation](self._state, "traffic_annotation", False)
        self.imports = InMemoryImportRepository(self._state)
        self.web_imports = InMemoryRepository[WebImportReceipt](self._state, "web_import", False)
        self.graphs = InMemoryGraphRepository(self._state)
        self.publications = InMemoryRepository[ExtensionPublication](self._state, "extension_publication", True)
        self.source_snapshots = InMemoryRepository[SourceSnapshot](self._state, "source_snapshot", True)
        self.oob_interactions = InMemoryRepository[OOBInteraction](self._state, "oob_interaction", True)
        self.workers = InMemoryRepository[WorkerRegistration](self._state, "worker", True)
        self.events = InMemoryEventLog(self._state)
