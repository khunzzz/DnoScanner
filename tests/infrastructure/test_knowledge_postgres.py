from __future__ import annotations

import asyncio
import os
from datetime import datetime
from pathlib import Path
from uuid import uuid4

import psycopg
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

pytestmark = pytest.mark.integration
DSN = os.getenv("DNOSCANNER_TEST_DATABASE_DSN", "postgresql://dnoscanner:dnoscanner@127.0.0.1:55433/dnoscanner")


@pytest.fixture(scope="module", autouse=True)
def migrated_schema() -> None:
    asyncio.run(PostgresMigrator(DSN).apply())

    async def clean() -> None:
        async with await psycopg.AsyncConnection.connect(DSN) as connection:
            await connection.execute("TRUNCATE knowledge_documents")

    asyncio.run(clean())


class FixedClock:
    def __init__(self, now: datetime) -> None:
        self.value = now

    def now(self) -> datetime:
        return self.value


@pytest.mark.asyncio
async def test_postgres_knowledge_fts_and_citations(scope: Scope, now: datetime, tmp_path: Path) -> None:
    state = InMemoryState()
    workspace_id = new_id()
    vault = InMemorySecretVault()
    reference = await vault.create(EngagementId(workspace_id), DSN.encode())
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
