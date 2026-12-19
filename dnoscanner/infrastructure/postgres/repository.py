from __future__ import annotations

from contextlib import AbstractAsyncContextManager
from types import TracebackType
from typing import Protocol, cast
from uuid import UUID

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from dnoscanner.application.errors import AggregateAlreadyExists, AggregateNotFound, OptimisticConcurrencyError
from dnoscanner.application.unit_of_work import UnitOfWork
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

from .codec import DomainCodec
from .pool import PostgresConnectionSource


class RecordWithId(Protocol):
    @property
    def id(self) -> UUID: ...


class RecordWithVersion(Protocol):
    @property
    def version(self) -> int: ...


class PostgresRepository[T: RecordWithId]:
    def __init__(
        self,
        connection: psycopg.AsyncConnection,
        aggregate_type: str,
        model_type: type[T],
        versioned: bool,
    ) -> None:
        self._connection = connection
        self._type = aggregate_type
        self._codec = DomainCodec(model_type)
        self._schema_version = self._codec.schema_version
        self._versioned = versioned

    async def get(self, workspace_id: UUID, aggregate_id: UUID) -> T | None:
        cursor = await self._connection.execute(
            """
            SELECT payload, schema_version FROM domain_aggregates
            WHERE aggregate_type = %s AND aggregate_id = %s AND workspace_id = %s
            """,
            (self._type, aggregate_id, workspace_id),
        )
        row = await cursor.fetchone()
        return None if row is None else self._codec.load(row[0], row[1])

    async def get_many(self, workspace_id: UUID, aggregate_ids: tuple[UUID, ...]) -> tuple[T, ...]:
        if not aggregate_ids:
            return ()
        cursor = await self._connection.execute(
            """
            SELECT payload, schema_version FROM domain_aggregates
            WHERE aggregate_type = %s AND workspace_id = %s AND aggregate_id = ANY(%s)
            ORDER BY aggregate_id
            """,
            (self._type, workspace_id, list(aggregate_ids)),
        )
        rows = await cursor.fetchall()
        return tuple(self._codec.load(row[0], row[1]) for row in rows)

    async def add(self, workspace_id: UUID, aggregate: T) -> None:
        engagement_id = cast(UUID | None, getattr(aggregate, "engagement_id", None))
        version = cast(int, getattr(aggregate, "version", 1))
        try:
            await self._connection.execute(
                """
                INSERT INTO domain_aggregates (
                    aggregate_type, aggregate_id, workspace_id, engagement_id,
                    version, schema_version, payload
                ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    self._type,
                    aggregate.id,
                    workspace_id,
                    engagement_id,
                    version,
                    self._schema_version,
                    Jsonb(self._codec.dump(aggregate)),
                ),
            )
        except psycopg.errors.UniqueViolation as exc:
            raise AggregateAlreadyExists(self._type, aggregate.id) from exc

    async def save(self, workspace_id: UUID, aggregate: T, expected_version: int) -> None:
        if not self._versioned:
            raise TypeError(f"{self._type} is immutable")
        new_version = cast(RecordWithVersion, aggregate).version
        if new_version <= expected_version:
            raise OptimisticConcurrencyError(self._type, aggregate.id, expected_version)
        cursor = await self._connection.execute(
            """
            UPDATE domain_aggregates
            SET version = %s, payload = %s, schema_version = %s, updated_at = NOW()
            WHERE aggregate_type = %s AND aggregate_id = %s
              AND workspace_id = %s AND version = %s
            """,
            (
                new_version,
                Jsonb(self._codec.dump(aggregate)),
                self._schema_version,
                self._type,
                aggregate.id,
                workspace_id,
                expected_version,
            ),
        )
        if cursor.rowcount == 1:
            return
        if await self.get(workspace_id, aggregate.id) is None:
            raise AggregateNotFound(self._type, aggregate.id)
        raise OptimisticConcurrencyError(self._type, aggregate.id, expected_version)

    async def list(self, workspace_id: UUID, engagement_id: UUID) -> tuple[T, ...]:
        cursor = await self._connection.execute(
            """
            SELECT payload, schema_version FROM domain_aggregates
            WHERE aggregate_type = %s AND workspace_id = %s
              AND (engagement_id = %s OR (engagement_id IS NULL AND workspace_id = %s))
            ORDER BY created_at, aggregate_id
            """,
            (self._type, workspace_id, engagement_id, workspace_id),
        )
        rows = await cursor.fetchall()
        return tuple(self._codec.load(row[0], row[1]) for row in rows)


class PostgresArtifactRepository(PostgresRepository[ArtifactRef]):
    def __init__(self, connection: psycopg.AsyncConnection) -> None:
        super().__init__(connection, "artifact", ArtifactRef, False)

    async def list_by_hash(self, content_hash: Fingerprint) -> tuple[ArtifactRef, ...]:
        cursor = await self._connection.execute(
            """
            SELECT payload, schema_version FROM domain_aggregates
            WHERE aggregate_type = 'artifact' AND payload->'sha256'->>'value' = %s
            ORDER BY workspace_id, aggregate_id
            """,
            (content_hash.value,),
        )
        rows = await cursor.fetchall()
        return tuple(self._codec.load(row[0], row[1]) for row in rows)


class PostgresSessionRepository(PostgresRepository[Session]):
    def __init__(self, connection: psycopg.AsyncConnection) -> None:
        super().__init__(connection, "session", Session, True)

    async def get_by_role_origin(
        self,
        workspace_id: UUID,
        engagement_id: UUID,
        role: str,
        origin: Origin,
    ) -> Session | None:
        cursor = await self._connection.execute(
            """
            SELECT payload, schema_version FROM domain_aggregates
            WHERE aggregate_type = 'session' AND workspace_id = %s AND engagement_id = %s
              AND payload->>'role' = %s
              AND payload->'origin'->>'scheme' = %s
              AND payload->'origin'->>'host' = %s
              AND (payload->'origin'->>'port')::int = %s
            """,
            (workspace_id, engagement_id, role, origin.scheme, origin.host, origin.port),
        )
        row = await cursor.fetchone()
        return None if row is None else self._codec.load(row[0], row[1])


class PostgresImportRepository(PostgresRepository[HarImportReceipt]):
    def __init__(self, connection: psycopg.AsyncConnection) -> None:
        super().__init__(connection, "har_import", HarImportReceipt, False)

    async def get_by_source(
        self,
        workspace_id: UUID,
        engagement_id: UUID,
        source_hash: Fingerprint,
    ) -> HarImportReceipt | None:
        cursor = await self._connection.execute(
            """
            SELECT payload, schema_version FROM domain_aggregates
            WHERE aggregate_type = 'har_import' AND workspace_id = %s AND engagement_id = %s
              AND payload->'source_hash'->>'value' = %s
            """,
            (workspace_id, engagement_id, source_hash.value),
        )
        row = await cursor.fetchone()
        return None if row is None else self._codec.load(row[0], row[1])


class PostgresRequestTemplateRepository(PostgresRepository[RequestTemplate]):
    def __init__(self, connection: psycopg.AsyncConnection) -> None:
        super().__init__(connection, "request_template", RequestTemplate, False)


class PostgresTrafficRepository(PostgresRepository[TrafficExchange]):
    def __init__(self, connection: psycopg.AsyncConnection) -> None:
        super().__init__(connection, "traffic_exchange", TrafficExchange, False)


class PostgresExecutionRepository(PostgresRepository[ExecutionRecord]):
    def __init__(self, connection: psycopg.AsyncConnection) -> None:
        super().__init__(connection, "execution", ExecutionRecord, True)

    async def get_by_idempotency(
        self,
        workspace_id: UUID,
        engagement_id: UUID,
        idempotency_key: str,
    ) -> ExecutionRecord | None:
        cursor = await self._connection.execute(
            """
            SELECT payload, schema_version FROM domain_aggregates
            WHERE aggregate_type = 'execution' AND workspace_id = %s AND engagement_id = %s
              AND payload->>'idempotency_key' = %s
            """,
            (workspace_id, engagement_id, idempotency_key),
        )
        row = await cursor.fetchone()
        return None if row is None else self._codec.load(row[0], row[1])


class PostgresGraphRepository:
    def __init__(self, connection: psycopg.AsyncConnection) -> None:
        self._connection = connection
        self._codec = DomainCodec(DomainGraph)
        self._schema_version = self._codec.schema_version

    async def list(self, workspace_id: UUID, engagement_id: UUID) -> tuple[DomainGraph, ...]:
        cursor = await self._connection.execute(
            """
            SELECT payload, schema_version FROM domain_graphs
            WHERE workspace_id = %s AND engagement_id = %s
            ORDER BY kind
            """,
            (workspace_id, engagement_id),
        )
        rows = await cursor.fetchall()
        return tuple(self._codec.load(row[0], row[1]) for row in rows)

    async def get(self, workspace_id: UUID, engagement_id: UUID, kind: GraphKind) -> DomainGraph | None:
        cursor = await self._connection.execute(
            """
            SELECT payload, schema_version FROM domain_graphs
            WHERE workspace_id = %s AND engagement_id = %s AND kind = %s
            """,
            (workspace_id, engagement_id, kind.value),
        )
        row = await cursor.fetchone()
        return None if row is None else self._codec.load(row[0], row[1])

    async def add(self, workspace_id: UUID, graph: DomainGraph) -> None:
        try:
            await self._connection.execute(
                """
                INSERT INTO domain_graphs (
                    engagement_id, workspace_id, kind, version, schema_version, payload
                ) VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (
                    graph.engagement_id,
                    workspace_id,
                    graph.kind.value,
                    graph.version,
                    self._schema_version,
                    Jsonb(self._codec.dump(graph)),
                ),
            )
        except psycopg.errors.UniqueViolation as exc:
            raise AggregateAlreadyExists("graph", graph.engagement_id) from exc

    async def save(self, workspace_id: UUID, graph: DomainGraph, expected_version: int) -> None:
        if graph.version <= expected_version:
            raise OptimisticConcurrencyError("graph", graph.engagement_id, expected_version)
        cursor = await self._connection.execute(
            """
            UPDATE domain_graphs
            SET version = %s, payload = %s, schema_version = %s, updated_at = NOW()
            WHERE workspace_id = %s AND engagement_id = %s AND kind = %s AND version = %s
            """,
            (
                graph.version,
                Jsonb(self._codec.dump(graph)),
                self._schema_version,
                workspace_id,
                graph.engagement_id,
                graph.kind.value,
                expected_version,
            ),
        )
        if cursor.rowcount == 1:
            return
        if await self.get(workspace_id, graph.engagement_id, graph.kind) is None:
            raise AggregateNotFound("graph", graph.engagement_id)
        raise OptimisticConcurrencyError("graph", graph.engagement_id, expected_version)


class PostgresEventLog:
    def __init__(self, connection: psycopg.AsyncConnection) -> None:
        self._connection = connection

    async def append(self, workspace_id: UUID, event: EventEnvelope) -> None:
        if event.workspace_id != workspace_id:
            raise ValueError("Event workspace does not match Unit of Work")
        try:
            await self._connection.execute(
                """
                INSERT INTO domain_events (
                    event_id, workspace_id, engagement_id, event_type,
                    aggregate_type, aggregate_id, aggregate_version, occurred_at, payload
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    event.event_id,
                    event.workspace_id,
                    event.engagement_id,
                    event.event_type,
                    event.aggregate_type,
                    event.aggregate_id,
                    event.aggregate_version,
                    event.occurred_at,
                    Jsonb(event.model_dump(mode="json")),
                ),
            )
        except psycopg.errors.UniqueViolation as exc:
            raise AggregateAlreadyExists("event", event.event_id) from exc
        await self._connection.execute("INSERT INTO outbox (event_id) VALUES (%s)", (event.event_id,))

    async def list(self, workspace_id: UUID, engagement_id: UUID | None = None) -> tuple[EventEnvelope, ...]:
        if engagement_id is None:
            cursor = await self._connection.execute(
                "SELECT payload FROM domain_events WHERE workspace_id = %s ORDER BY sequence",
                (workspace_id,),
            )
        else:
            cursor = await self._connection.execute(
                """
                SELECT payload FROM domain_events
                WHERE workspace_id = %s AND engagement_id = %s ORDER BY sequence
                """,
                (workspace_id, engagement_id),
            )
        rows = await cursor.fetchall()
        return tuple(EventEnvelope.from_json_value(row[0]) for row in rows)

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
        conditions = [sql.SQL("workspace_id = %s"), sql.SQL("sequence > %s")]
        parameters: list[object] = [workspace_id, after]
        if engagement_id is not None:
            conditions.append(sql.SQL("engagement_id = %s"))
            parameters.append(engagement_id)
        if event_types:
            conditions.append(sql.SQL("event_type = ANY(%s)"))
            parameters.append(list(event_types))
        if role is not None:
            conditions.append(sql.SQL("(payload->>'payload_json')::jsonb->>'role' = %s"))
            parameters.append(role)
        parameters.append(limit)
        query = sql.SQL(
            """
            SELECT sequence, payload FROM domain_events
            WHERE {conditions}
            ORDER BY sequence LIMIT %s
            """
        ).format(conditions=sql.SQL(" AND ").join(conditions))
        cursor = await self._connection.execute(query, parameters)
        rows = await cursor.fetchall()
        return tuple(EventRecord(row[0], EventEnvelope.from_json_value(row[1])) for row in rows)


class PostgresUnitOfWork:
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

    def __init__(self, dsn: str, *, pool: AsyncConnectionPool | None = None) -> None:
        self._connections = PostgresConnectionSource(dsn, pool)
        self._connection: psycopg.AsyncConnection | None = None
        self._context: AbstractAsyncContextManager[psycopg.AsyncConnection] | None = None
        self._committed = False

    async def __aenter__(self) -> PostgresUnitOfWork:
        self._context = self._connections.connect()
        self._connection = await self._context.__aenter__()
        connection = self._connection
        self.workspaces = PostgresRepository[Workspace](connection, "workspace", Workspace, True)
        self.engagements = PostgresRepository[Engagement](connection, "engagement", Engagement, True)
        self.intents = PostgresRepository[Intent](connection, "intent", Intent, True)
        self.hypotheses = PostgresRepository[Hypothesis](connection, "hypothesis", Hypothesis, True)
        self.findings = PostgresRepository[Finding](connection, "finding", Finding, True)
        self.verification_runs = PostgresRepository[VerificationRun](
            connection, "verification_run", VerificationRun, True
        )
        self.sessions = PostgresSessionRepository(connection)
        self.coverage = PostgresRepository[CoverageRecord](connection, "coverage", CoverageRecord, True)
        self.approvals = PostgresRepository[ApprovalRequest](connection, "approval", ApprovalRequest, True)
        self.budgets = PostgresRepository[BudgetAccount](connection, "budget", BudgetAccount, True)
        self.briefs = PostgresRepository[EngagementBrief](connection, "brief", EngagementBrief, True)
        self.domain_packs = PostgresRepository[DomainPack](connection, "domain_pack", DomainPack, True)
        self.knowledge_sources = PostgresRepository[KnowledgeSource](
            connection, "knowledge_source", KnowledgeSource, True
        )
        self.knowledge_documents = PostgresRepository[KnowledgeDocument](
            connection, "knowledge_document", KnowledgeDocument, True
        )
        self.identities = PostgresRepository[TestIdentity](connection, "identity", TestIdentity, True)
        self.executions = PostgresExecutionRepository(connection)
        self.planning = PostgresRepository[PlanningState](connection, "planning", PlanningState, True)
        self.actions = PostgresRepository[Action](connection, "action", Action, False)
        self.observations = PostgresRepository[Observation](connection, "observation", Observation, False)
        self.artifacts = PostgresArtifactRepository(connection)
        self.evidence = PostgresRepository[Evidence](connection, "evidence", Evidence, False)
        self.cleanups = PostgresRepository[CleanupRecord](connection, "cleanup", CleanupRecord, True)
        self.intercepts = PostgresRepository[InterceptedRequest](connection, "intercept", InterceptedRequest, True)
        self.request_templates = PostgresRequestTemplateRepository(connection)
        self.traffic = PostgresTrafficRepository(connection)
        self.traffic_annotations = PostgresRepository[TrafficAnnotation](
            connection, "traffic_annotation", TrafficAnnotation, False
        )
        self.imports = PostgresImportRepository(connection)
        self.web_imports = PostgresRepository[WebImportReceipt](connection, "web_import", WebImportReceipt, False)
        self.graphs = PostgresGraphRepository(connection)
        self.publications = PostgresRepository[ExtensionPublication](
            connection, "extension_publication", ExtensionPublication, True
        )
        self.tool_locks = PostgresRepository[ToolLock](connection, "tool_lock", ToolLock, False)
        self.target_profiles = PostgresRepository[TargetProfile](connection, "target_profile", TargetProfile, True)
        self.source_snapshots = PostgresRepository[SourceSnapshot](connection, "source_snapshot", SourceSnapshot, True)
        self.oob_interactions = PostgresRepository[OOBInteraction](connection, "oob_interaction", OOBInteraction, True)
        self.workers = PostgresRepository[WorkerRegistration](connection, "worker", WorkerRegistration, True)
        self.events = PostgresEventLog(connection)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if self._connection is None:
            return
        if not self._committed:
            await self._connection.rollback()
        if self._context is not None:
            await self._context.__aexit__(exc_type, exc_value, traceback)
        self._connection = None
        self._context = None

    async def commit(self) -> None:
        if self._connection is None:
            raise RuntimeError("Unit of Work is not active")
        await self._connection.commit()
        self._committed = True

    async def rollback(self) -> None:
        if self._connection is not None:
            await self._connection.rollback()


class PostgresUnitOfWorkFactory:
    def __init__(self, dsn: str, *, pool: AsyncConnectionPool | None = None) -> None:
        self._dsn = dsn
        self._pool = pool

    def __call__(self) -> UnitOfWork:
        return PostgresUnitOfWork(self._dsn, pool=self._pool)
