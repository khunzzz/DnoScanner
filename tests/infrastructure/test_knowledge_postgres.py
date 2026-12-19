from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from uuid import uuid4

import pytest

from dnoscanner.application.evidence import EvidenceService
from dnoscanner.application.knowledge import KnowledgeService
from dnoscanner.domain.engagement import Engagement, Scope
from dnoscanner.domain.ids import AssetId, EngagementId, new_id
from dnoscanner.domain.knowledge import KnowledgeSourceKind
from dnoscanner.infrastructure.artifacts.local import LocalArtifactStore
from dnoscanner.infrastructure.knowledge.factory import KnowledgeProviderFactory
from dnoscanner.infrastructure.persistence.memory import InMemoryState, InMemoryUnitOfWork
from dnoscanner.infrastructure.postgres.migrator import PostgresMigrator
from dnoscanner.infrastructure.secrets.memory import InMemorySecretVault

pytestmark = [pytest.mark.integration, pytest.mark.postgres]


@pytest.fixture(autouse=True)
def migrated_schema(test_database_dsn: str) -> None:
    asyncio.run(PostgresMigrator(test_database_dsn).apply())


class FixedClock:
    def __init__(self, now: datetime) -> None:
        self.value = now

    def now(self) -> datetime:
        return self.value


@pytest.mark.asyncio
async def test_postgres_knowledge_fts_and_citations(
    scope: Scope, now: datetime, tmp_path: Path, test_database_dsn: str
) -> None:
    state = InMemoryState()
    workspace_id = new_id()
    vault = InMemorySecretVault()
    reference = await vault.create(EngagementId(workspace_id), test_database_dsn.encode())
    service = KnowledgeService(
        lambda: InMemoryUnitOfWork(state),
        KnowledgeProviderFactory(vault),
        EvidenceService(lambda: InMemoryUnitOfWork(state), LocalArtifactStore(tmp_path), FixedClock(now)),
        FixedClock(now),
    )
    source = await service.register_source(
        workspace_id,
        "reports",
        KnowledgeSourceKind.POSTGRES,
        {"dsn_ref": {"id": reference.id, "engagement_id": str(reference.engagement_id), "version": 1}},
        actor="operator",
        correlation_id=uuid4(),
    )
    document = await service.import_document(
        workspace_id,
        source.source.id,
        "Race condition report",
        "https://reports.example/race",
        b"Coupon refund race and replay investigation",
        actor="operator",
        correlation_id=uuid4(),
    )

    hits = await service.search(workspace_id, "coupon")
    slice_ = await service.inspect(workspace_id, document.id)
    citation = await service.citations(workspace_id, document.id)
    engagement = Engagement.create(workspace_id, "shop", scope, created_at=now)
    hypothesis = await service.create_hypothesis(
        workspace_id,
        engagement.id,
        document.id,
        statement="Replay after refund",
        asset_ids=(AssetId(new_id()),),
        role="user_a",
        risk_area="business_logic",
        action_class="replay",
        minimal_experiment="Replay",
        success_criteria="Accepted",
        falsification_criteria="Rejected",
        actor="operator",
        correlation_id=uuid4(),
    )

    assert hits.hits and hits.hits[0].document_id == document.id
    assert "replay" in slice_.text
    assert citation.url == document.url
    assert hypothesis.external_citations
    assert await service.doctor(workspace_id) == (
        {"source_id": str(source.source.id), "name": "reports", "healthy": True},
    )
