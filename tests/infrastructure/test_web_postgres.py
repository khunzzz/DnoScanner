from __future__ import annotations

import asyncio
import os
from datetime import datetime
from uuid import uuid4

import psycopg
import pytest
import pytest_asyncio

from dnoscanner.contracts.events import EventEnvelope
from dnoscanner.contracts.traffic import HarImportReceipt, ReplayMode, RequestTemplate, TrafficExchange
from dnoscanner.domain.common import Fingerprint
from dnoscanner.domain.engagement import Engagement, Origin, Scope, Workspace
from dnoscanner.domain.ids import (
    ActionId,
    EvidenceId,
    ImportId,
    RequestTemplateId,
    TrafficExchangeId,
    WorkspaceId,
    new_id,
)
from dnoscanner.domain.noise import NoiseLimit
from dnoscanner.domain.secrets import SecretRef
from dnoscanner.domain.session import Session
from dnoscanner.infrastructure.postgres.migrator import PostgresMigrator
from dnoscanner.infrastructure.postgres.repository import PostgresUnitOfWork
from dnoscanner.infrastructure.rate_limits.postgres import PostgresRequestGate

pytestmark = pytest.mark.integration
DSN = os.getenv(
    "DNOSCANNER_TEST_DATABASE_DSN",
    "postgresql://dnoscanner:dnoscanner@127.0.0.1:55433/dnoscanner",
)


@pytest.fixture(scope="module", autouse=True)
def migrated_schema() -> None:
    asyncio.run(PostgresMigrator(DSN).apply())


@pytest_asyncio.fixture(autouse=True)
async def clean_schema() -> None:
    async with await psycopg.AsyncConnection.connect(DSN) as connection:
        await connection.execute(
            "TRUNCATE request_gates, request_gate_totals, outbox, inbox, domain_events, domain_aggregates, domain_graphs RESTART IDENTITY CASCADE"
        )


@pytest.mark.asyncio
async def test_web_repositories_cursor_and_workspace_isolation(now: datetime, scope: Scope) -> None:
    workspace = Workspace.create("client")
    other_workspace = WorkspaceId(new_id())
    engagement = Engagement.create(workspace.id, "shop", scope=scope, created_at=now)
    origin = Origin.parse("https://example.com")
    secret = SecretRef("a" * 32, engagement.id)
    session = Session.create(engagement.id, "user_a", origin, (secret,), created_at=now)
    template = RequestTemplate(
        id=RequestTemplateId(new_id()),
        engagement_id=engagement.id,
        origin=origin,
        method="GET",
        path="/orders",
        source_evidence_id=EvidenceId(new_id()),
        source_role="user_a",
        created_at=now,
    )
    exchange = TrafficExchange(
        id=TrafficExchangeId(new_id()),
        engagement_id=engagement.id,
        action_id=ActionId(new_id()),
        request_template_id=template.id,
        origin=origin,
        method="GET",
        path="/orders",
        query_hash=None,
        role="user_a",
        session_id=session.id,
        session_version="1",
        scope_version=1,
        replay_mode=ReplayMode.PROOF,
        status_code=200,
        evidence_ids=(EvidenceId(new_id()),),
        recorded_at=now,
    )
    receipt = HarImportReceipt(
        id=ImportId(new_id()),
        engagement_id=engagement.id,
        source_hash=Fingerprint.for_bytes(b"har"),
        raw_evidence_id=EvidenceId(new_id()),
        redacted_evidence_id=EvidenceId(new_id()),
        request_template_ids=(template.id,),
        observation_ids=(),
        session_ids=(session.id,),
        created_at=now,
    )
    event = EventEnvelope.create(
        event_type="traffic.recorded",
        schema_version=1,
        occurred_at=now,
        workspace_id=workspace.id,
        engagement_id=engagement.id,
        aggregate_type="traffic_exchange",
        aggregate_id=exchange.id,
        aggregate_version=1,
        actor="test",
        correlation_id=uuid4(),
        payload={"role": "user_a"},
    )
    async with PostgresUnitOfWork(DSN) as uow:
        await uow.workspaces.add(workspace.id, workspace)
        await uow.engagements.add(workspace.id, engagement)
        await uow.sessions.add(workspace.id, session)
        await uow.request_templates.add(workspace.id, template)
        await uow.traffic.add(workspace.id, exchange)
        await uow.imports.add(workspace.id, receipt)
        await uow.events.append(workspace.id, event)
        await uow.commit()

    async with PostgresUnitOfWork(DSN) as uow:
        assert await uow.sessions.get_by_role_origin(workspace.id, engagement.id, "user_a", origin) == session
        assert await uow.imports.get_by_source(workspace.id, engagement.id, receipt.source_hash) == receipt
        assert await uow.traffic.get(other_workspace, exchange.id) is None
        first = await uow.events.read(workspace.id, engagement.id, role="user_a")
        assert len(first) == 1 and first[0].event.event_id == event.event_id
        assert await uow.events.read(workspace.id, engagement.id, after=first[0].sequence) == ()
        assert await uow.events.read(workspace.id, engagement.id, role="user_b") == ()
        await uow.commit()


@pytest.mark.asyncio
async def test_postgres_request_gate_is_atomic() -> None:
    gate = PostgresRequestGate(DSN)
    engagement_id = new_id()
    workspace_id = WorkspaceId(new_id())
    origin = Origin.parse("https://example.com")
    limit = NoiseLimit(requests_per_second=100, max_concurrency=1, max_requests=4)
    active = 0
    maximum = 0

    async def run() -> None:
        nonlocal active, maximum
        async with gate.acquire(workspace_id, engagement_id, new_id(), origin, limit):
            active += 1
            maximum = max(maximum, active)
            await asyncio.sleep(0.05)
            active -= 1

    await asyncio.gather(*(run() for _ in range(4)))
    assert maximum == 1
    async with await psycopg.AsyncConnection.connect(DSN) as connection:
        cursor = await connection.execute(
            "SELECT request_count FROM request_gate_totals WHERE engagement_id = %s", (engagement_id,)
        )
        row = await cursor.fetchone()
        assert row is not None and row[0] == 4
