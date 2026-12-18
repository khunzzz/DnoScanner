from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import replace
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from dnoscanner.application.errors import AggregateNotFound
from dnoscanner.application.evidence import EvidenceService
from dnoscanner.application.unit_of_work import UnitOfWork
from dnoscanner.contracts.events import EventEnvelope
from dnoscanner.contracts.knowledge import Citation, DocumentSlice, KnowledgeHit, QuerySpec
from dnoscanner.domain.common import Fingerprint, deterministic_id
from dnoscanner.domain.evidence import EvidenceRole
from dnoscanner.domain.hypothesis import Hypothesis
from dnoscanner.domain.ids import AssetId, DocumentId, EngagementId, KnowledgeSourceId, WorkspaceId
from dnoscanner.domain.knowledge import KnowledgeDocument, KnowledgeSource, KnowledgeSourceKind
from dnoscanner.ports.clock import Clock
from dnoscanner.ports.knowledge import KnowledgeProvider, KnowledgeProviderFactory
from dnoscanner.telemetry import redact_text

SECRET_PATTERNS = (
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]+"),
    re.compile(r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
)


class SourceResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    source: KnowledgeSource
    duplicate: bool = False


class KnowledgeSearchResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    hits: tuple[KnowledgeHit, ...]


class KnowledgeService:
    def __init__(
        self,
        uow_factory: Callable[[], UnitOfWork],
        factory: KnowledgeProviderFactory,
        evidence: EvidenceService,
        clock: Clock,
    ) -> None:
        self._uow_factory = uow_factory
        self._factory = factory
        self._evidence = evidence
        self._clock = clock
        self._providers: dict[KnowledgeSourceId, KnowledgeProvider] = {}

    async def register_source(
        self,
        workspace_id: WorkspaceId,
        name: str,
        kind: KnowledgeSourceKind,
        config: dict[str, object],
        *,
        actor: str,
        correlation_id: UUID,
    ) -> SourceResult:
        source = replace(KnowledgeSource.create(workspace_id, name, kind, config), created_at=self._clock.now())
        async with self._uow_factory() as uow:
            existing = await uow.knowledge_sources.list(workspace_id, workspace_id)
            duplicate = next((item for item in existing if item.name == name and item.kind == kind), None)
            if duplicate is not None:
                return SourceResult(source=duplicate, duplicate=True)
            await uow.knowledge_sources.add(workspace_id, source)
            await uow.events.append(
                workspace_id,
                EventEnvelope.create(
                    event_type="knowledge.source_added",
                    schema_version=1,
                    occurred_at=source.created_at,
                    workspace_id=workspace_id,
                    engagement_id=None,
                    aggregate_type="knowledge_source",
                    aggregate_id=source.id,
                    aggregate_version=1,
                    actor=actor,
                    correlation_id=correlation_id,
                    payload={"name": name, "kind": kind.value},
                ),
            )
            await uow.commit()
        return SourceResult(source=source)

    async def import_document(
        self,
        workspace_id: WorkspaceId,
        source_id: KnowledgeSourceId,
        title: str,
        url: str,
        content: bytes,
        *,
        external_id: str | None = None,
        namespace: str = "public",
        document_type: str = "report",
        language: str = "unknown",
        license: str = "unknown",
        actor: str,
        correlation_id: UUID,
    ) -> KnowledgeDocument:
        async with self._uow_factory() as uow:
            source = await uow.knowledge_sources.get(workspace_id, source_id)
            if source is None:
                raise AggregateNotFound("knowledge_source", source_id)
            existing = await uow.knowledge_documents.list(workspace_id, workspace_id)
            external_id = external_id or str(deterministic_id("dnoscanner.knowledge.external.v1", url))
            duplicate = next(
                (item for item in existing if item.source_id == source_id and item.external_id == external_id),
                None,
            )
            if duplicate is not None and duplicate.content_hash.value == Fingerprint.for_bytes(content).value:
                return duplicate
            document = KnowledgeDocument.create(
                workspace_id,
                source_id,
                external_id,
                title,
                url,
                content,
                language=language,
                license=license,
                document_type=document_type,
                namespace=namespace,
                fetched_at=self._clock.now(),
            )
            imported_evidence = await self._evidence.prepare(
                None,
                content,
                "text/plain",
                "knowledge",
                EvidenceRole.CONTEXT,
                "knowledge.import",
                source_action_id=None,
                asset_ids=(),
                scope_version=1,
                target_build="external",
                session_version="none",
                acl=() if namespace == "public" else ("sensitive",),
            )
            await self._evidence.persist(
                uow,
                workspace_id,
                imported_evidence,
                actor=actor,
                correlation_id=correlation_id,
            )
            provider = await self._provider(source)
            await provider.index(document, self._redact(content))
            await uow.knowledge_documents.add(workspace_id, document)
            await uow.events.append(
                workspace_id,
                EventEnvelope.create(
                    event_type="knowledge.document_imported",
                    schema_version=1,
                    occurred_at=document.fetched_at,
                    workspace_id=workspace_id,
                    engagement_id=None,
                    aggregate_type="knowledge_document",
                    aggregate_id=document.id,
                    aggregate_version=1,
                    actor=actor,
                    correlation_id=correlation_id,
                    payload={
                        "source_id": str(source_id),
                        "document_id": str(document.id),
                        "content_hash": document.content_hash.value,
                        "trust": document.trust,
                        "namespace": namespace,
                    },
                ),
            )
            await uow.commit()
        return document

    async def search(
        self,
        workspace_id: WorkspaceId,
        text: str,
        *,
        source_id: KnowledgeSourceId | None = None,
        namespace: str = "public",
        limit: int = 10,
    ) -> KnowledgeSearchResult:
        async with self._uow_factory() as uow:
            sources = await uow.knowledge_sources.list(workspace_id, workspace_id)
            await uow.commit()
        if source_id is not None:
            sources = tuple(item for item in sources if item.id == source_id)
        query = QuerySpec(text=text, namespace=namespace, limit=limit)
        all_hits = []
        for source in sources:
            if not source.enabled:
                continue
            if source.kind != KnowledgeSourceKind.POSTGRES and not source.config.get("allow_external_query", False):
                raise PermissionError(f"Query disclosure is disabled for source {source.name}")
            all_hits.append(await (await self._provider(source)).search(query))
        ranked: dict[UUID, tuple[KnowledgeHit, float]] = {}
        for hits in all_hits:
            for rank, hit in enumerate(hits, start=1):
                current, score = ranked.get(hit.document_id, (hit, 0.0))
                ranked[hit.document_id] = (current, score + 1 / (60 + rank))
        return KnowledgeSearchResult(
            hits=tuple(
                hit.model_copy(update={"score": score})
                for hit, score in sorted(ranked.values(), key=lambda item: item[1], reverse=True)[:limit]
            )
        )

    async def inspect(self, workspace_id: WorkspaceId, document_id: DocumentId) -> DocumentSlice:
        source = await self._source_for_document(workspace_id, document_id)
        return await (await self._provider(source)).fetch(document_id)

    async def citations(self, workspace_id: WorkspaceId, document_id: DocumentId) -> Citation:
        source = await self._source_for_document(workspace_id, document_id)
        return await (await self._provider(source)).citations(document_id)

    async def create_hypothesis(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        document_id: DocumentId,
        *,
        statement: str,
        asset_ids: tuple[AssetId, ...],
        role: str,
        risk_area: str,
        action_class: str,
        minimal_experiment: str,
        success_criteria: str,
        falsification_criteria: str,
        actor: str,
        correlation_id: UUID,
    ) -> Hypothesis:
        citation = await self.citations(workspace_id, document_id)
        hypothesis = Hypothesis.create(
            engagement_id,
            statement,
            asset_ids,
            role,
            risk_area,
            action_class,
            (),
            minimal_experiment,
            success_criteria,
            falsification_criteria,
            created_at=self._clock.now(),
        ).with_citations((f"{citation.url}#sha256={citation.content_hash}",))
        async with self._uow_factory() as uow:
            await uow.hypotheses.add(workspace_id, hypothesis)
            await uow.events.append(
                workspace_id,
                EventEnvelope.create(
                    event_type="knowledge.hypothesis_created",
                    schema_version=1,
                    occurred_at=self._clock.now(),
                    workspace_id=workspace_id,
                    engagement_id=engagement_id,
                    aggregate_type="hypothesis",
                    aggregate_id=hypothesis.id,
                    aggregate_version=1,
                    actor=actor,
                    correlation_id=correlation_id,
                    payload={
                        "document_id": str(document_id),
                        "citation": citation.url,
                        "content_hash": citation.content_hash,
                    },
                ),
            )
            await uow.commit()
        return hypothesis

    async def sources(self, workspace_id: WorkspaceId) -> tuple[KnowledgeSource, ...]:
        async with self._uow_factory() as uow:
            sources = await uow.knowledge_sources.list(workspace_id, workspace_id)
            await uow.commit()
        return sources

    async def doctor(self, workspace_id: WorkspaceId) -> tuple[dict[str, object], ...]:
        result = []
        for source in await self.sources(workspace_id):
            provider = await self._provider(source)
            result.append({"source_id": str(source.id), "name": source.name, "healthy": await provider.health()})
        return tuple(result)

    async def _provider(self, source: KnowledgeSource) -> KnowledgeProvider:
        provider = self._providers.get(source.id)
        if provider is None:
            provider = await self._factory.create(source)
            self._providers[source.id] = provider
        return provider

    async def _source_for_document(
        self,
        workspace_id: WorkspaceId,
        document_id: DocumentId,
    ) -> KnowledgeSource:
        async with self._uow_factory() as uow:
            document = await uow.knowledge_documents.get(workspace_id, document_id)
            if document is None:
                raise AggregateNotFound("knowledge_document", document_id)
            source = await uow.knowledge_sources.get(workspace_id, document.source_id)
            await uow.commit()
        if source is None:
            raise AggregateNotFound("knowledge_source", document.source_id)
        return source

    @staticmethod
    def _redact(content: bytes) -> str:
        text = redact_text(content.decode("utf-8", errors="replace"))
        for pattern in SECRET_PATTERNS:
            text = pattern.sub("[redacted]", text)
        return text
