from __future__ import annotations

from datetime import datetime
from pathlib import Path
from uuid import uuid4

import pytest

from dnoscanner.application.evidence import EvidenceService
from dnoscanner.application.knowledge import KnowledgeService
from dnoscanner.contracts.knowledge import Citation, DocumentSlice, KnowledgeHit, QuerySpec
from dnoscanner.domain.engagement import Engagement, Scope
from dnoscanner.domain.ids import AssetId, new_id
from dnoscanner.domain.knowledge import KnowledgeDocument, KnowledgeSource, KnowledgeSourceKind
from dnoscanner.infrastructure.artifacts.local import LocalArtifactStore
from dnoscanner.infrastructure.persistence.memory import InMemoryState, InMemoryUnitOfWork


class FixedClock:
    def __init__(self, now: datetime) -> None:
        self.value = now

    def now(self) -> datetime:
        return self.value


class FakeProvider:
    def __init__(self) -> None:
        self.documents: dict = {}

    async def health(self) -> bool:
        return True

    async def index(self, document: KnowledgeDocument, redacted_text: str) -> None:
        self.documents[document.id] = (document, redacted_text)

    async def search(self, query: QuerySpec) -> tuple[KnowledgeHit, ...]:
        hits = []
        for document, text in self.documents.values():
            if query.text.lower() not in text.lower():
                continue
            hits.append(
                KnowledgeHit(
                    document_id=document.id,
                    source_id=document.source_id,
                    title=document.title,
                    url=document.url,
                    snippet=text[:500],
                    score=1.0,
                )
            )
        return tuple(hits[: query.limit])

    async def fetch(self, document_id, offset: int = 0, length: int = 4000) -> DocumentSlice:
        text = self.documents[document_id][1]
        return DocumentSlice(document_id=document_id, text=text[offset : offset + length], offset=offset, length=length)

    async def citations(self, document_id) -> Citation:
        document = self.documents[document_id][0]
        return Citation(
            document_id=document.id,
            external_id=document.external_id,
            url=document.url,
            content_hash=document.content_hash.value,
        )


class FakeFactory:
    def __init__(self) -> None:
        self.providers = {}

    async def create(self, source: KnowledgeSource) -> FakeProvider:
        return self.providers.setdefault(source.id, FakeProvider())


@pytest.mark.asyncio
async def test_external_report_is_redacted_and_creates_cited_hypothesis(
    scope: Scope, now: datetime, tmp_path: Path
) -> None:
    state = InMemoryState()
    workspace_id = new_id()
    engagement = Engagement.create(workspace_id, "shop", scope, created_at=now)
    factory = FakeFactory()
    service = KnowledgeService(
        lambda: InMemoryUnitOfWork(state),
        factory,
        EvidenceService(lambda: InMemoryUnitOfWork(state), LocalArtifactStore(tmp_path), FixedClock(now)),
        FixedClock(now),
    )

    source = await service.register_source(
        workspace_id,
        "public-reports",
        KnowledgeSourceKind.POSTGRES,
        {},
        actor="operator",
        correlation_id=uuid4(),
    )
    document = await service.import_document(
        workspace_id,
        source.source.id,
        "Coupon refund race report",
        "https://reports.example/coupon-race",
        b"Coupon refund race allows reuse. token=private",
        actor="operator",
        correlation_id=uuid4(),
    )
    hits = await service.search(workspace_id, "refund")
    hypothesis = await service.create_hypothesis(
        workspace_id,
        engagement.id,
        document.id,
        statement="Coupon may become reusable after refund",
        asset_ids=(AssetId(new_id()),),
        role="user_a",
        risk_area="business_logic",
        action_class="stateful_replay",
        minimal_experiment="Redeem, refund, redeem again",
        success_criteria="Second redemption succeeds",
        falsification_criteria="Second redemption rejected",
        actor="operator",
        correlation_id=uuid4(),
    )

    assert hits.hits[0].document_id == document.id
    assert "private" not in hits.hits[0].snippet
    assert hypothesis.external_citations
    assert "sha256=" in hypothesis.external_citations[0]
    assert not state.records.get("finding")
    assert all(b"private" not in event.to_canonical_bytes() for event in state.events)


@pytest.mark.asyncio
async def test_external_query_requires_disclosure_opt_in(now: datetime) -> None:
    state = InMemoryState()
    workspace_id = new_id()
    service = KnowledgeService(
        lambda: InMemoryUnitOfWork(state),
        FakeFactory(),
        EvidenceService(lambda: InMemoryUnitOfWork(state), LocalArtifactStore(Path(new_id().hex)), FixedClock(now)),
        FixedClock(now),
    )
    await service.register_source(
        workspace_id,
        "external-mcp",
        KnowledgeSourceKind.MCP,
        {"endpoint": "https://knowledge.example"},
        actor="operator",
        correlation_id=uuid4(),
    )

    with pytest.raises(PermissionError, match="disclosure"):
        await service.search(workspace_id, "private target query")


def test_source_config_rejects_raw_secrets() -> None:
    with pytest.raises(ValueError, match="secret references"):
        KnowledgeSource.create(
            new_id(),
            "unsafe",
            KnowledgeSourceKind.POSTGRES,
            {"dsn": "postgresql://private"},
        )
