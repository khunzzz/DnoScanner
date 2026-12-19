from __future__ import annotations

import asyncio
from datetime import datetime
from uuid import UUID, uuid4

import psycopg
import pytest

from dnoscanner.application.actions import ActionService, BudgetExceeded
from dnoscanner.application.errors import OptimisticConcurrencyError
from dnoscanner.contracts.events import EventEnvelope
from dnoscanner.domain.budget import Usage
from dnoscanner.domain.common import Fingerprint
from dnoscanner.domain.engagement import Engagement, Goal, Origin, Scope, Workspace
from dnoscanner.domain.evidence import ArtifactRef, Evidence, EvidenceRole
from dnoscanner.domain.execution import Action, ActionSpec
from dnoscanner.domain.graphs import DomainGraph, GraphKind, GraphNode, Provenance, ProvenanceStatus
from dnoscanner.domain.ids import IntentId, new_id
from dnoscanner.domain.planning import PlanningState
from dnoscanner.infrastructure.postgres.migrator import PostgresMigrator
from dnoscanner.infrastructure.postgres.outbox import PostgresInbox, PostgresOutboxAdmin, PostgresOutboxRelay
from dnoscanner.infrastructure.postgres.pool import create_postgres_pool
from dnoscanner.infrastructure.postgres.repository import PostgresUnitOfWork

pytestmark = [pytest.mark.integration, pytest.mark.postgres]


@pytest.fixture(autouse=True)
def migrated_schema(test_database_dsn: str) -> None:
    asyncio.run(PostgresMigrator(test_database_dsn).apply())
    assert asyncio.run(PostgresMigrator(test_database_dsn).apply()) == ()


def make_event(workspace: Workspace, engagement: Engagement, now: datetime) -> EventEnvelope:
    return EventEnvelope.create(
        event_type="engagement.created",
        schema_version=1,
        occurred_at=now,
        workspace_id=workspace.id,
        engagement_id=engagement.id,
        aggregate_type="engagement",
        aggregate_id=engagement.id,
        aggregate_version=engagement.version,
        actor="test",
        correlation_id=uuid4(),
    )


@pytest.mark.asyncio
async def test_postgres_aggregate_round_trip_and_optimistic_version(
    scope: Scope, now: datetime, test_database_dsn: str
) -> None:
    workspace = Workspace.create("client")
    engagement = Engagement.create(workspace.id, "shop", scope, created_at=now)
    engagement = engagement.with_goals((Goal.create("Goal", "Proof"),), now)
    async with PostgresUnitOfWork(test_database_dsn) as uow:
        await uow.workspaces.add(workspace.id, workspace)
        await uow.engagements.add(workspace.id, engagement)
        await uow.events.append(workspace.id, make_event(workspace, engagement, now))
        await uow.commit()

    async with PostgresUnitOfWork(test_database_dsn) as uow:
        restored = await uow.engagements.get(workspace.id, engagement.id)
        assert restored == engagement
        assert await uow.engagements.get(UUID(int=0), engagement.id) is None
        assert restored is not None
        await uow.engagements.save(workspace.id, restored.mark_ready(now), 2)
        await uow.commit()

    with pytest.raises(OptimisticConcurrencyError):
        async with PostgresUnitOfWork(test_database_dsn) as uow:
            await uow.engagements.save(workspace.id, engagement.mark_ready(now), 2)
            await uow.commit()


@pytest.mark.asyncio
async def test_postgres_rollback_is_atomic(scope: Scope, now: datetime, test_database_dsn: str) -> None:
    workspace = Workspace.create("client")
    engagement = Engagement.create(workspace.id, "shop", scope, created_at=now)

    with pytest.raises(RuntimeError, match="failure"):
        async with PostgresUnitOfWork(test_database_dsn) as uow:
            await uow.engagements.add(workspace.id, engagement)
            await uow.events.append(workspace.id, make_event(workspace, engagement, now))
            raise RuntimeError("failure")

    async with PostgresUnitOfWork(test_database_dsn) as uow:
        assert await uow.engagements.get(workspace.id, engagement.id) is None
        assert await uow.events.list(workspace.id) == ()
        await uow.commit()


@pytest.mark.asyncio
async def test_domain_events_are_append_only(scope: Scope, now: datetime, test_database_dsn: str) -> None:
    workspace = Workspace.create("client")
    engagement = Engagement.create(workspace.id, "shop", scope, created_at=now)
    event = make_event(workspace, engagement, now)
    async with PostgresUnitOfWork(test_database_dsn) as uow:
        await uow.events.append(workspace.id, event)
        await uow.commit()

    with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
        async with await psycopg.AsyncConnection.connect(test_database_dsn) as connection:
            await connection.execute(
                "UPDATE domain_events SET event_type = 'changed' WHERE event_id = %s", (event.event_id,)
            )


@pytest.mark.asyncio
async def test_graph_and_evidence_round_trip(now: datetime, scope: Scope, test_database_dsn: str) -> None:
    workspace = Workspace.create("client")
    engagement = Engagement.create(workspace.id, "shop", scope, created_at=now)
    artifact = ArtifactRef.create(engagement.id, b"proof", "text/plain", "user_a", created_at=now)
    evidence = Evidence.capture(artifact, EvidenceRole.PROOF, "test", captured_at=now)
    provenance = Provenance("test", ProvenanceStatus.OBSERVED, now, (evidence.id,))
    node = GraphNode.create(engagement.id, "asset", "shop", {"origin": "https://example.com"}, provenance)
    graph = DomainGraph(engagement.id, GraphKind.ASSET).put_node(node)

    async with PostgresUnitOfWork(test_database_dsn) as uow:
        await uow.artifacts.add(workspace.id, artifact)
        await uow.evidence.add(workspace.id, evidence)
        await uow.graphs.add(workspace.id, graph)
        await uow.commit()

    async with PostgresUnitOfWork(test_database_dsn) as uow:
        assert await uow.evidence.get(workspace.id, evidence.id) == evidence
        assert await uow.evidence.get_many(workspace.id, (evidence.id,)) == (evidence,)
        assert await uow.evidence.get_many(new_id(), (evidence.id,)) == ()
        assert await uow.graphs.get(workspace.id, engagement.id, GraphKind.ASSET) == graph
        await uow.commit()


class FailingOncePublisher:
    def __init__(self) -> None:
        self.calls: list[UUID] = []

    async def publish(self, event: EventEnvelope) -> None:
        self.calls.append(event.event_id)
        if len(self.calls) == 1:
            raise RuntimeError("temporary")


class AlwaysFailingPublisher:
    async def publish(self, event: EventEnvelope) -> None:
        raise RuntimeError("permanent")


class SuccessfulPublisher:
    async def publish(self, event: EventEnvelope) -> None:
        return None


@pytest.mark.asyncio
async def test_outbox_retries_then_publishes_and_inbox_deduplicates(
    scope: Scope, now: datetime, test_database_dsn: str
) -> None:
    workspace = Workspace.create("client")
    engagement = Engagement.create(workspace.id, "shop", scope, created_at=now)
    event = make_event(workspace, engagement, now)
    async with PostgresUnitOfWork(test_database_dsn) as uow:
        await uow.events.append(workspace.id, event)
        await uow.commit()

    publisher = FailingOncePublisher()
    relay = PostgresOutboxRelay(test_database_dsn, publisher)
    assert await relay.run_once() == 0
    async with await psycopg.AsyncConnection.connect(test_database_dsn) as connection:
        await connection.execute("UPDATE outbox SET available_at = NOW()")
        inbox = PostgresInbox(connection)
        assert await inbox.try_record("worker", event.event_id)
        assert not await inbox.try_record("worker", event.event_id)

    assert await relay.run_once() == 1
    assert publisher.calls == [event.event_id, event.event_id]


@pytest.mark.asyncio
async def test_outbox_moves_permanent_failure_to_dead_letter(
    scope: Scope, now: datetime, test_database_dsn: str
) -> None:
    workspace = Workspace.create("client")
    engagement = Engagement.create(workspace.id, "shop", scope, created_at=now)
    event = make_event(workspace, engagement, now)
    async with PostgresUnitOfWork(test_database_dsn) as uow:
        await uow.events.append(workspace.id, event)
        await uow.commit()

    relay = PostgresOutboxRelay(test_database_dsn, AlwaysFailingPublisher(), max_attempts=1)
    assert await relay.run_once() == 0

    async with await psycopg.AsyncConnection.connect(test_database_dsn) as connection:
        cursor = await connection.execute("SELECT dead_lettered_at, last_error FROM outbox")
        row = await cursor.fetchone()
    assert row is not None
    assert row[0] is not None
    assert row[1] == "RuntimeError"

    admin = PostgresOutboxAdmin(test_database_dsn)
    dead = await admin.list_dead_letters()
    assert len(dead) == 1 and dead[0].event.event_id == event.event_id
    assert dead[0].last_error == "RuntimeError"
    assert await admin.retry(event.event_id)
    assert await PostgresOutboxRelay(test_database_dsn, SuccessfulPublisher()).run_once() == 1
    assert await admin.list_dead_letters() == ()


class FixedClock:
    def __init__(self, value: datetime) -> None:
        self._value = value

    def now(self) -> datetime:
        return self._value


@pytest.mark.asyncio
async def test_concurrent_dispatch_cannot_overspend_budget(scope: Scope, now: datetime, test_database_dsn: str) -> None:
    workspace = Workspace.create("client")
    engagement = Engagement.create(workspace.id, "shop", scope, created_at=now)
    engagement = engagement.with_goals((Goal.create("Goal", "Proof"),), now).mark_ready(now).start(now)
    async with PostgresUnitOfWork(test_database_dsn) as uow:
        await uow.workspaces.add(workspace.id, workspace)
        await uow.engagements.add(workspace.id, engagement)
        await uow.commit()

    service = ActionService(lambda: PostgresUnitOfWork(test_database_dsn), FixedClock(now))
    budget = await service.create_budget(
        workspace.id,
        engagement.id,
        Usage(requests=5),
        actor="operator",
        correlation_id=uuid4(),
    )
    prepared = []
    for _ in range(2):
        action = Action.create(
            engagement.id,
            IntentId(new_id()),
            ActionSpec.create("http.request", "https://example.com", {}),
            idempotency_key=uuid4().hex,
            created_at=now,
        )
        prepared.append(
            await service.prepare(
                workspace.id,
                engagement.id,
                action,
                origin=Origin.parse("https://example.com"),
                actor="agent",
                correlation_id=uuid4(),
            )
        )

    results = await asyncio.gather(
        *(
            service.mark_dispatched(
                workspace.id,
                engagement.id,
                item.execution.id,
                item.execution.version,
                budget.id,
                budget.version,
                Usage(requests=4),
                f"worker-{index}",
                origin=Origin.parse("https://example.com"),
                actor="worker",
                correlation_id=uuid4(),
            )
            for index, item in enumerate(prepared)
        ),
        return_exceptions=True,
    )

    assert sum(not isinstance(result, Exception) for result in results) == 1
    assert sum(isinstance(result, OptimisticConcurrencyError | BudgetExceeded) for result in results) == 1
    async with PostgresUnitOfWork(test_database_dsn) as uow:
        account = await uow.budgets.get(workspace.id, budget.id)
        assert account is not None
        assert account.reserved.requests == 4
        assert account.settled.requests == 0
        await uow.commit()


@pytest.mark.asyncio
async def test_planning_state_round_trip(scope: Scope, now: datetime, test_database_dsn: str) -> None:
    workspace = Workspace.create("client")
    engagement = Engagement.create(workspace.id, "shop", scope, created_at=now)
    planning = PlanningState.create(engagement.id, created_at=now)
    fingerprint = Fingerprint.create("test", {"action": 1})

    async with PostgresUnitOfWork(test_database_dsn) as uow:
        await uow.planning.add(workspace.id, planning)
        await uow.commit()

    planning = planning.record_execution(fingerprint, failed=True, polling=True, now=now)
    async with PostgresUnitOfWork(test_database_dsn) as uow:
        await uow.planning.save(workspace.id, planning, 1)
        await uow.commit()

    async with PostgresUnitOfWork(test_database_dsn) as uow:
        restored = await uow.planning.get(workspace.id, planning.id)
        assert restored == planning
        assert await uow.planning.list(workspace.id, engagement.id) == (planning,)
        await uow.commit()


@pytest.mark.asyncio
async def test_pooled_uow_opens_lazily_and_closes_cleanly(test_database_dsn: str) -> None:
    workspace = Workspace.create("pooled")
    pool = create_postgres_pool(test_database_dsn, max_size=2)
    try:
        async with PostgresUnitOfWork(test_database_dsn, pool=pool) as uow:
            await uow.workspaces.add(workspace.id, workspace)
            await uow.commit()
        async with PostgresUnitOfWork(test_database_dsn, pool=pool) as uow:
            assert await uow.workspaces.get(workspace.id, workspace.id) == workspace
            await uow.commit()
    finally:
        await pool.close()


@pytest.mark.asyncio
async def test_outbox_ack_requires_current_claim_ownership(scope: Scope, now: datetime, test_database_dsn: str) -> None:
    workspace = Workspace.create("client")
    engagement = Engagement.create(workspace.id, "shop", scope, created_at=now)
    event = make_event(workspace, engagement, now)
    async with PostgresUnitOfWork(test_database_dsn) as uow:
        await uow.events.append(workspace.id, event)
        await uow.commit()

    class StealClaimPublisher:
        async def publish(self, event: EventEnvelope) -> None:
            async with await psycopg.AsyncConnection.connect(test_database_dsn) as connection:
                await connection.execute(
                    "UPDATE outbox SET claim_token = %s WHERE event_id = %s",
                    (uuid4(), event.event_id),
                )

    relay = PostgresOutboxRelay(test_database_dsn, StealClaimPublisher())
    assert await relay.run_once() == 0
    async with await psycopg.AsyncConnection.connect(test_database_dsn) as connection:
        cursor = await connection.execute("SELECT published_at FROM outbox WHERE event_id = %s", (event.event_id,))
        row = await cursor.fetchone()
    assert row is not None and row[0] is None
