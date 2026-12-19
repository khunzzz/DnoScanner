from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, TypeVar
from uuid import UUID

from dnoscanner.contracts.events import EventEnvelope
from dnoscanner.contracts.traffic import HarImportReceipt, RequestTemplate, TrafficExchange
from dnoscanner.domain.common import Fingerprint
from dnoscanner.domain.engagement import Origin
from dnoscanner.domain.evidence import ArtifactRef
from dnoscanner.domain.graphs import DomainGraph, GraphKind
from dnoscanner.domain.ledger import ExecutionRecord
from dnoscanner.domain.session import Session

T = TypeVar("T")


class AggregateRepository(Protocol[T]):
    async def get(self, workspace_id: UUID, aggregate_id: UUID) -> T | None: ...

    async def get_many(self, workspace_id: UUID, aggregate_ids: tuple[UUID, ...]) -> tuple[T, ...]: ...

    async def add(self, workspace_id: UUID, aggregate: T) -> None: ...

    async def save(self, workspace_id: UUID, aggregate: T, expected_version: int) -> None: ...

    async def list(self, workspace_id: UUID, engagement_id: UUID) -> tuple[T, ...]: ...


class RecordRepository(Protocol[T]):
    async def get(self, workspace_id: UUID, record_id: UUID) -> T | None: ...

    async def add(self, workspace_id: UUID, record: T) -> None: ...


class ArtifactRepository(AggregateRepository[ArtifactRef], Protocol):
    async def list_by_hash(self, content_hash: Fingerprint) -> tuple[ArtifactRef, ...]: ...


class SessionRepository(AggregateRepository[Session], Protocol):
    async def get_by_role_origin(
        self,
        workspace_id: UUID,
        engagement_id: UUID,
        role: str,
        origin: Origin,
    ) -> Session | None: ...


class ImportRepository(AggregateRepository[HarImportReceipt], Protocol):
    async def get_by_source(
        self,
        workspace_id: UUID,
        engagement_id: UUID,
        source_hash: Fingerprint,
    ) -> HarImportReceipt | None: ...


class RequestTemplateRepository(AggregateRepository[RequestTemplate], Protocol):
    pass


class TrafficRepository(AggregateRepository[TrafficExchange], Protocol):
    pass


class ExecutionRepository(AggregateRepository[ExecutionRecord], Protocol):
    async def get_by_idempotency(
        self,
        workspace_id: UUID,
        engagement_id: UUID,
        idempotency_key: str,
    ) -> ExecutionRecord | None: ...


class GraphRepository(Protocol):
    async def get(self, workspace_id: UUID, engagement_id: UUID, kind: GraphKind) -> DomainGraph | None: ...

    async def list(self, workspace_id: UUID, engagement_id: UUID) -> tuple[DomainGraph, ...]: ...

    async def add(self, workspace_id: UUID, graph: DomainGraph) -> None: ...

    async def save(self, workspace_id: UUID, graph: DomainGraph, expected_version: int) -> None: ...


@dataclass(frozen=True, slots=True)
class EventRecord:
    sequence: int
    event: EventEnvelope


class EventLog(Protocol):
    async def append(self, workspace_id: UUID, event: EventEnvelope) -> None: ...

    async def list(self, workspace_id: UUID, engagement_id: UUID | None = None) -> tuple[EventEnvelope, ...]: ...

    async def read(
        self,
        workspace_id: UUID,
        engagement_id: UUID | None = None,
        *,
        after: int = 0,
        limit: int = 100,
        event_types: tuple[str, ...] = (),
        role: str | None = None,
    ) -> tuple[EventRecord, ...]: ...
