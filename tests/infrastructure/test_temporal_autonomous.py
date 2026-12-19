from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from uuid import uuid4

import pytest
import pytest_asyncio
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from dnoscanner.composition import UnavailableVerifier, in_memory_core
from dnoscanner.contracts.workflows import AutonomousWorkflowInput, IntentWorkflowResult
from dnoscanner.domain.budget import Usage
from dnoscanner.domain.engagement import Engagement, Goal, Scope
from dnoscanner.domain.evidence import EvidenceRole
from dnoscanner.domain.execution import Action, ActionSpec, Intent, IntentState
from dnoscanner.domain.finding import EvidenceUse, Finding, VerificationState
from dnoscanner.domain.ids import ActionId, AssetId, ObservationId, new_id
from dnoscanner.domain.ledger import ExecutionState
from dnoscanner.domain.planning import CompletionStatus
from dnoscanner.infrastructure.persistence.memory import InMemoryUnitOfWork
from dnoscanner.infrastructure.temporal.autonomous import AutonomousWorkflow
from dnoscanner.ports.agents import FindingProposal, PlannerProposal, PlanningContext
from dnoscanner.ports.execution import ExecutorOutcome, ExecutorResult
from dnoscanner.ports.verifiers import Verdict, VerifierProposal
from tests.temporal_support import wait_for_approval

pytestmark = [pytest.mark.integration, pytest.mark.temporal]


class FixedClock:
    def __init__(self, now: datetime) -> None:
        self.value = now

    def now(self) -> datetime:
        return self.value


class OneIntentAgent:
    def __init__(self, intent: Intent) -> None:
        self.intent = intent

    async def plan(self, context: PlanningContext) -> PlannerProposal:
        if context.active_intents:
            return PlannerProposal()
        return PlannerProposal(intents=(self.intent,), model_id="test")


class MixedIntentAgent:
    def __init__(self, intents: tuple[Intent, ...]) -> None:
        self.intents = intents

    async def plan(self, context: PlanningContext) -> PlannerProposal:
        if context.active_intents:
            return PlannerProposal()
        return PlannerProposal(intents=self.intents, model_id="test")


class SuccessfulExecutor:
    async def execute(self, action: Action, attempt: int, context=None) -> ExecutorResult:
        return ExecutorResult(outcome=ExecutorOutcome.SUCCEEDED, observation_id=ObservationId(new_id()))


class FindingAgent:
    def __init__(self, candidate: FindingProposal | None = None) -> None:
        self.candidate = candidate

    async def plan(self, context: PlanningContext) -> PlannerProposal:
        if self.candidate is None:
            return PlannerProposal()
        return PlannerProposal(findings=(self.candidate,), model_id="test")


class ConfirmingVerifier:
    async def verify(self, context) -> VerifierProposal:
        return VerifierProposal(verdict=Verdict.CONFIRMED, notes=("Evidence accepted",))


@pytest_asyncio.fixture
async def temporal_environment():
    environment = await WorkflowEnvironment.start_time_skipping(
        data_converter=pydantic_data_converter,
        download_dest_dir=".tmp/temporal-test-server",
    )
    yield environment
    await environment.shutdown()


@pytest.mark.asyncio
async def test_autonomous_workflow_executes_and_completes_intent(
    scope: Scope,
    now: datetime,
    temporal_environment: WorkflowEnvironment,
) -> None:
    engagement_id = new_id()
    intent = Intent.propose(
        engagement_id,
        ActionSpec.create("probe", "local", {}),
        (AssetId(new_id()),),
        created_at=now,
    )
    core = in_memory_core(
        Path(".tmp/autonomous-artifacts"),
        FixedClock(now),
        SuccessfulExecutor(),
        OneIntentAgent(intent),
        UnavailableVerifier(),
    )
    workspace = await core.engagements.create_workspace("client", actor="operator", correlation_id=uuid4())
    engagement = Engagement.create(workspace.id, "lab", scope, created_at=now)
    engagement = engagement.with_goals((Goal.create("goal", "proof"),), now).mark_ready(now).start(now)
    engagement = replace(engagement, id=intent.engagement_id)
    async with InMemoryUnitOfWork(core.state) as uow:
        await uow.engagements.add(workspace.id, engagement)
        await uow.commit()
    budget = await core.actions.create_budget(
        workspace.id,
        engagement.id,
        Usage(actions=10),
        actor="operator",
        correlation_id=uuid4(),
    )
    input = AutonomousWorkflowInput(
        workspace_id=workspace.id,
        engagement_id=engagement.id,
        budget_id=budget.id,
        round_interval_seconds=1,
        max_rounds=2,
    )
    async with Worker(
        temporal_environment.client,
        task_queue="autonomous-test",
        workflows=list(core.workflows()),
        activities=list(core.activity_handlers()),
    ):
        handle = await temporal_environment.client.start_workflow(
            AutonomousWorkflow.run,
            input,
            id=f"autonomous-{uuid4()}",
            task_queue="autonomous-test",
        )
        result = await handle.result()

    assert result.rounds == 2
    assert result.completed_intents == 1
    assert result.state == CompletionStatus.BLOCKED
    async with InMemoryUnitOfWork(core.state) as uow:
        completed = await uow.intents.get(workspace.id, intent.id)
        assert completed is not None and completed.state == IntentState.COMPLETED
        await uow.commit()


@pytest.mark.asyncio
async def test_autonomous_abort_cancels_child_waiting_for_approval(
    scope: Scope,
    now: datetime,
    temporal_environment: WorkflowEnvironment,
) -> None:
    engagement_id = new_id()
    intent = Intent.propose(
        engagement_id,
        ActionSpec.create("probe", "local", {}, side_effecting=True),
        (AssetId(new_id()),),
        created_at=now,
    )
    immediate = Intent.propose(
        engagement_id,
        ActionSpec.create("probe", "local", {"mode": "immediate"}),
        (AssetId(new_id()),),
        created_at=now,
    )
    core = in_memory_core(
        Path(".tmp/autonomous-abort-artifacts"),
        FixedClock(now),
        SuccessfulExecutor(),
        MixedIntentAgent((intent, immediate)),
        UnavailableVerifier(),
    )
    workspace = await core.engagements.create_workspace("client", actor="operator", correlation_id=uuid4())
    engagement = Engagement.create(workspace.id, "lab", scope, created_at=now)
    engagement = engagement.with_goals((Goal.create("goal", "proof"),), now).mark_ready(now).start(now)
    engagement = replace(engagement, id=engagement_id)
    async with InMemoryUnitOfWork(core.state) as uow:
        await uow.engagements.add(workspace.id, engagement)
        await uow.commit()
    budget = await core.actions.create_budget(
        workspace.id,
        engagement.id,
        Usage(actions=10),
        actor="operator",
        correlation_id=uuid4(),
    )

    async with Worker(
        temporal_environment.client,
        task_queue="autonomous-abort-test",
        workflows=list(core.workflows()),
        activities=list(core.activity_handlers()),
    ):
        handle = await temporal_environment.client.start_workflow(
            AutonomousWorkflow.run,
            AutonomousWorkflowInput(
                workspace_id=workspace.id,
                engagement_id=engagement.id,
                budget_id=budget.id,
                round_interval_seconds=1,
                max_rounds=5,
            ),
            id=f"autonomous-{uuid4()}",
            task_queue="autonomous-abort-test",
        )
        async with asyncio.timeout(5):
            while True:
                async with InMemoryUnitOfWork(core.state) as uow:
                    executions = await uow.executions.list(workspace.id, engagement.id)
                    await uow.commit()
                if len(executions) == 2:
                    break
                await asyncio.sleep(0.01)
        approval_execution = next(item for item in executions if item.side_effecting)
        immediate_execution = next(item for item in executions if not item.side_effecting)
        child = temporal_environment.client.get_workflow_handle(
            f"intent-{approval_execution.action_id}",
            result_type=IntentWorkflowResult,
        )
        immediate_child = temporal_environment.client.get_workflow_handle(
            f"intent-{immediate_execution.action_id}",
            result_type=IntentWorkflowResult,
        )
        await wait_for_approval(child)
        assert (await immediate_child.result()).state == ExecutionState.SUCCEEDED

        assert await handle.execute_update(AutonomousWorkflow.abort) == "Autonomous workflow abort accepted"
        result = await asyncio.wait_for(handle.result(), timeout=5)
        child_result = await asyncio.wait_for(child.result(), timeout=5)

    assert result.aborted
    assert result.state == CompletionStatus.ABORTED
    assert result.rounds == 1
    assert result.completed_intents == 1
    assert result.failed_intents == 1
    assert child_result.state == ExecutionState.CANCELLED
    async with InMemoryUnitOfWork(core.state) as uow:
        execution = await uow.executions.get(workspace.id, approval_execution.id)
        completed = await uow.intents.get(workspace.id, intent.id)
        await uow.commit()
    assert execution is not None and execution.state == ExecutionState.CANCELLED
    assert completed is not None and completed.state == IntentState.CANCELLED


@pytest.mark.asyncio
async def test_autonomous_workflow_verifies_finding_and_completes_goal(
    scope: Scope,
    now: datetime,
    temporal_environment: WorkflowEnvironment,
) -> None:
    asset_id = AssetId(new_id())
    agent = FindingAgent()
    core = in_memory_core(
        Path(".tmp/autonomous-verification-artifacts"),
        FixedClock(now),
        SuccessfulExecutor(),
        agent,
        ConfirmingVerifier(),
    )
    workspace = await core.engagements.create_workspace("client", actor="operator", correlation_id=uuid4())
    engagement = Engagement.create(workspace.id, "lab", scope, created_at=now)
    engagement = engagement.with_goals((Goal.create("goal", "proof"),), now).mark_ready(now).start(now)
    async with InMemoryUnitOfWork(core.state) as uow:
        await uow.engagements.add(workspace.id, engagement)
        await uow.commit()
    evidence = []
    for role in (
        EvidenceRole.BASELINE,
        EvidenceRole.PROOF,
        EvidenceRole.VERIFICATION,
        EvidenceRole.NEGATIVE_CONTROL,
    ):
        item = await core.evidence.capture(
            workspace.id,
            engagement.id,
            role.value.encode(),
            "text/plain",
            "user_a",
            role,
            "test",
            source_action_id=ActionId(new_id()),
            asset_ids=(asset_id,),
            scope_version=engagement.scope.version,
            target_build="build-1",
            session_version="session-1",
            actor="test",
            correlation_id=uuid4(),
        )
        evidence.append(EvidenceUse(item.id, role))
    finding = Finding.draft(
        engagement.id,
        (asset_id,),
        "Missing ownership check",
        "authorization",
        "orders API",
        "Cross-role read",
        "Private object returned",
        "Enforce ownership",
        demonstrated_impact="Private fields disclosed",
        goal_ids=(engagement.goals[0].id,),
        created_at=now,
    )
    agent.candidate = FindingProposal(finding=finding, evidence=tuple(evidence))
    budget = await core.actions.create_budget(
        workspace.id,
        engagement.id,
        Usage(actions=10),
        actor="operator",
        correlation_id=uuid4(),
    )

    async with Worker(
        temporal_environment.client,
        task_queue="autonomous-verification-test",
        workflows=list(core.workflows()),
        activities=list(core.activity_handlers()),
    ):
        handle = await temporal_environment.client.start_workflow(
            AutonomousWorkflow.run,
            AutonomousWorkflowInput(
                workspace_id=workspace.id,
                engagement_id=engagement.id,
                budget_id=budget.id,
                round_interval_seconds=1,
                max_rounds=2,
            ),
            id=f"autonomous-{uuid4()}",
            task_queue="autonomous-verification-test",
        )
        result = await handle.result()

    assert result.state == CompletionStatus.COMPLETED
    assert result.completed_verifications == 1
    assert result.confirmed_findings == 1
    verified = await core.findings.get(workspace.id, finding.id)
    assert verified.verification == VerificationState.CONFIRMED
