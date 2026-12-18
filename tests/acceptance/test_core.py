from __future__ import annotations

import asyncio
import os
from datetime import datetime
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
import pytest_asyncio
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from dnoscanner.application.actions import PolicyDenied
from dnoscanner.composition import postgres_core
from dnoscanner.contracts.events import EventEnvelope
from dnoscanner.contracts.workflows import IntentWorkflowInput, VerificationWorkflowInput
from dnoscanner.domain.budget import Usage
from dnoscanner.domain.coverage import CoverageRecord, WebCoverageCell
from dnoscanner.domain.engagement import Goal, Origin, Scope
from dnoscanner.domain.evidence import EvidenceQuote, EvidenceRole
from dnoscanner.domain.execution import Action, ActionSpec, Intent, Observation
from dnoscanner.domain.finding import EvidenceUse, Finding, VerificationState
from dnoscanner.domain.hypothesis import Hypothesis
from dnoscanner.domain.ids import AssetId, IntentId, ObservationId, WorkspaceId, new_id
from dnoscanner.domain.ledger import ExecutionState
from dnoscanner.domain.planning import CompletionStatus
from dnoscanner.domain.verification import VerificationProfile
from dnoscanner.infrastructure.postgres.migrator import PostgresMigrator
from dnoscanner.infrastructure.postgres.outbox import PostgresOutboxRelay
from dnoscanner.infrastructure.postgres.repository import PostgresUnitOfWork
from dnoscanner.infrastructure.temporal.workflows import IntentWorkflow
from dnoscanner.ports.agents import PlannerProposal, PlanningContext
from dnoscanner.ports.execution import ExecutorOutcome, ExecutorResult
from dnoscanner.ports.verifiers import Verdict, VerificationContext, VerifierProposal
from tests.infrastructure.test_temporal_workflows import wait_for_approval

pytestmark = pytest.mark.integration
DSN = os.getenv(
    "DNOSCANNER_TEST_DATABASE_DSN",
    "postgresql://dnoscanner:dnoscanner@127.0.0.1:55433/dnoscanner",
)


class FixedClock:
    def __init__(self, value: datetime) -> None:
        self._value = value

    def now(self) -> datetime:
        return self._value


class QueueAgent:
    def __init__(self) -> None:
        self.proposals: list[PlannerProposal] = []
        self.calls = 0

    async def plan(self, context: PlanningContext) -> PlannerProposal:
        self.calls += 1
        return self.proposals.pop(0) if self.proposals else PlannerProposal()


class ConfirmingVerifier:
    async def verify(self, context: VerificationContext) -> VerifierProposal:
        return VerifierProposal(verdict=Verdict.CONFIRMED, notes=("Raw evidence independently accepted",))


class SuccessfulExecutor:
    def __init__(self) -> None:
        self.observation_id = ObservationId(new_id())
        self.calls = 0

    async def execute(self, action: Action, attempt: int, context=None) -> ExecutorResult:
        self.calls += 1
        return ExecutorResult(
            outcome=ExecutorOutcome.SUCCEEDED,
            actual=Usage(requests=1),
            receipt="receipt-1",
            observation_id=self.observation_id,
        )


class CollectPublisher:
    def __init__(self) -> None:
        self.events: list[EventEnvelope] = []

    async def publish(self, event: EventEnvelope) -> None:
        self.events.append(event)


@pytest.fixture(scope="module", autouse=True)
def migrated_schema() -> None:
    asyncio.run(PostgresMigrator(DSN).apply())

    async def clean() -> None:
        async with await psycopg.AsyncConnection.connect(DSN) as connection:
            await connection.execute(
                "TRUNCATE request_gates, request_gate_totals, outbox, inbox, domain_events, domain_aggregates, domain_graphs RESTART IDENTITY CASCADE"
            )

    asyncio.run(clean())


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def temporal_environment():
    environment = await WorkflowEnvironment.start_time_skipping(
        data_converter=pydantic_data_converter,
        download_dest_dir=".tmp/temporal-test-server",
    )
    yield environment
    await environment.shutdown()


@pytest.mark.asyncio(loop_scope="module")
async def test_core_acceptance(
    temporal_environment: WorkflowEnvironment,
    scope: Scope,
    now: datetime,
    tmp_path: Path,
) -> None:
    agent = QueueAgent()
    executor = SuccessfulExecutor()
    core = postgres_core(DSN, tmp_path, FixedClock(now), executor, agent, ConfirmingVerifier())
    secret = "raw-secret-that-must-not-leak"

    workspace = await core.engagements.create_workspace("client", actor="operator", correlation_id=uuid4())
    engagement = await core.engagements.create_engagement(
        workspace.id,
        "shop",
        scope,
        (Goal.create("Access control", "Cross-role proof with independent verification"),),
        actor="operator",
        correlation_id=uuid4(),
    )
    engagement = await core.engagements.mark_ready(
        workspace.id,
        engagement.id,
        engagement.version,
        actor="operator",
        correlation_id=uuid4(),
    )
    engagement = await core.engagements.start(
        workspace.id,
        engagement.id,
        engagement.version,
        actor="operator",
        correlation_id=uuid4(),
    )
    budget = await core.actions.create_budget(
        workspace.id,
        engagement.id,
        Usage(requests=5),
        actor="operator",
        correlation_id=uuid4(),
    )
    asset_id = AssetId(new_id())
    hypothesis = Hypothesis.create(
        engagement.id,
        "Cross-role object access",
        (asset_id,),
        "user_b",
        "authorization",
        "replay",
        (),
        "Repeat another user's request",
        "Private object returned",
        "Access denied",
        created_at=now,
    )
    intent = Intent.propose(
        engagement.id,
        ActionSpec.create("http.request", "https://example.com", {"method": "POST"}, side_effecting=True),
        (asset_id,),
        hypothesis_id=hypothesis.id,
        created_at=now,
    )
    agent.proposals.append(PlannerProposal(hypotheses=(hypothesis, hypothesis), intents=(intent, intent)))
    planning_result = await core.planning.run_round(
        workspace.id,
        engagement.id,
        actor="planner",
        correlation_id=uuid4(),
    )
    assert len(planning_result.accepted_intent_ids) == 1
    assert planning_result.duplicate_count == 2

    out_of_scope = Action.create(
        engagement.id,
        IntentId(new_id()),
        ActionSpec.create("http.request", "https://other.example", {}),
        created_at=now,
    )
    with pytest.raises(PolicyDenied):
        await core.actions.prepare(
            workspace.id,
            engagement.id,
            out_of_scope,
            origin=Origin.parse("https://other.example"),
            actor="agent",
            correlation_id=uuid4(),
        )

    async with PostgresUnitOfWork(DSN) as uow:
        accepted_intent = await uow.intents.get(workspace.id, planning_result.accepted_intent_ids[0])
        planning = await uow.planning.list(workspace.id, engagement.id)
        assert accepted_intent is not None and len(planning) == 1
        await uow.commit()
    action = Action.create(
        engagement.id,
        accepted_intent.id,
        accepted_intent.action,
        idempotency_key="accepted-intent-1",
        created_at=now,
    )
    workflow_input = IntentWorkflowInput(
        workspace_id=workspace.id,
        engagement_id=engagement.id,
        action=action,
        budget_id=budget.id,
        budget_version=budget.version,
        estimate=Usage(requests=1),
        origin=Origin.parse("https://example.com"),
        approval_timeout_seconds=30,
        approval_ttl_seconds=30,
    )
    task_queue = f"acceptance-{uuid4()}"
    async with Worker(
        temporal_environment.client,
        task_queue=task_queue,
        workflows=list(core.workflows()),
        activities=list(core.activity_handlers()),
    ):
        handle = await temporal_environment.client.start_workflow(
            IntentWorkflow.run,
            workflow_input,
            id=f"intent-{uuid4()}",
            task_queue=task_queue,
        )
        await wait_for_approval(handle)
        await handle.execute_update(IntentWorkflow.approve, "operator")
        execution_result = await handle.result()
        assert execution_result.state == ExecutionState.SUCCEEDED
        history = await handle.fetch_history()
        assert secret not in str(history.events)

        coverage = CoverageRecord.unexplored(
            engagement.id,
            WebCoverageCell(asset_id, "/orders/1", "POST", "user_b", "authorization"),
        )
        async with PostgresUnitOfWork(DSN) as uow:
            await uow.coverage.add(workspace.id, coverage)
            await uow.commit()

        evidence = {}
        for role in (
            EvidenceRole.BASELINE,
            EvidenceRole.PROOF,
            EvidenceRole.VERIFICATION,
            EvidenceRole.NEGATIVE_CONTROL,
        ):
            payload = f"{secret}:{role.value}".encode()
            evidence[role] = await core.evidence.capture(
                workspace.id,
                engagement.id,
                payload,
                "text/plain",
                "user_b",
                role,
                "acceptance-executor",
                source_action_id=action.id,
                asset_ids=(asset_id,),
                scope_version=engagement.scope.version,
                target_build="build-1",
                session_version="session-1",
                quote=EvidenceQuote(payload.decode(), 0, len(payload)),
                actor="executor",
                correlation_id=uuid4(),
            )

        observation = Observation.create(
            engagement.id,
            action.id,
            "acceptance-executor",
            "Cross-role response captured",
            tuple(item.id for item in evidence.values()),
            observed_at=now,
        )
        observation = Observation(
            id=executor.observation_id,
            engagement_id=observation.engagement_id,
            action_id=observation.action_id,
            source=observation.source,
            observed_at=observation.observed_at,
            evidence_ids=observation.evidence_ids,
            summary=observation.summary,
        )
        observed = await core.observations.record(
            workspace.id,
            observation,
            anchor_asset_id=asset_id,
            coverage_id=coverage.id,
            planning_id=planning[0].id,
            action_fingerprint=action.spec.fingerprint,
            actor="executor",
            correlation_id=uuid4(),
        )
        assert observed.coverage is not None

        finding = Finding.draft(
            engagement.id,
            (asset_id,),
            "Caller controlled object identifier",
            "authorization",
            "orders API",
            "Cross-role order read",
            "Private order returned to another role",
            "Authorize every object access",
            demonstrated_impact="Private order fields were disclosed",
            created_at=now,
        )
        finding = await core.findings.submit(
            workspace.id,
            finding,
            tuple(EvidenceUse(item.id, role) for role, item in evidence.items()),
            actor="worker",
            correlation_id=uuid4(),
        )
        verification_run = await core.verification.start_validation(
            workspace.id,
            finding.id,
            "build-1",
            actor="verifier",
            correlation_id=uuid4(),
        )
        verification_handle = await temporal_environment.client.start_workflow(
            core.workflows()[2].run,
            VerificationWorkflowInput(
                workspace_id=workspace.id,
                run_id=verification_run.id,
                expected_run_version=verification_run.version,
                profile=VerificationProfile("generic", 1),
            ),
            id=f"verification-{uuid4()}",
            task_queue=task_queue,
        )
        verified = await verification_handle.result()
        assert verified.finding.verification == VerificationState.CONFIRMED

        async with PostgresUnitOfWork(DSN) as uow:
            current_intent = await uow.intents.get(workspace.id, accepted_intent.id)
            current_planning = await uow.planning.get(workspace.id, planning[0].id)
            assert current_intent is not None and current_planning is not None
            current_intent = current_intent.lease("acceptance-worker", now.replace(year=now.year + 1), now)
            current_intent = current_intent.dispatch("acceptance-worker", now).complete("acceptance-worker", now)
            await uow.intents.save(workspace.id, current_intent, accepted_intent.version)
            await uow.planning.save(
                workspace.id,
                current_planning.record_goal_proof(engagement.goals[0].id, (evidence[EvidenceRole.PROOF].id,), now),
                current_planning.version,
            )
            await uow.commit()

    completed = await core.planning.run_round(
        workspace.id,
        engagement.id,
        actor="planner",
        correlation_id=uuid4(),
    )
    assert completed.decision.status == CompletionStatus.COMPLETED

    publisher = CollectPublisher()
    relay = PostgresOutboxRelay(DSN, publisher)
    while await relay.run_once(batch_size=100):
        pass
    assert await relay.run_once(batch_size=100) == 0
    assert len({event.event_id for event in publisher.events}) == len(publisher.events)

    async with PostgresUnitOfWork(DSN) as uow:
        events = await uow.events.list(workspace.id)
        assert await uow.engagements.get(WorkspaceId(new_id()), engagement.id) is None
        await uow.commit()
    assert events
    assert all(secret.encode() not in event.to_canonical_bytes() for event in events)
    assert executor.calls == 1
