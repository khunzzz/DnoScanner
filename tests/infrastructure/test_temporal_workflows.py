from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from uuid import uuid4

import pytest
import pytest_asyncio
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, Worker

from dnoscanner.application.actions import ActionService
from dnoscanner.contracts.workflows import (
    CommandReceipt,
    IntentWorkflowInput,
)
from dnoscanner.domain.budget import Usage
from dnoscanner.domain.engagement import Engagement, Goal, Origin, Scope, Workspace
from dnoscanner.domain.execution import Action, ActionSpec
from dnoscanner.domain.ids import IntentId, ObservationId, new_id
from dnoscanner.domain.ledger import ExecutionState
from dnoscanner.infrastructure.persistence.memory import InMemoryState, InMemoryUnitOfWork
from dnoscanner.infrastructure.temporal.activities import CoreActivities
from dnoscanner.infrastructure.temporal.workflows import IntentWorkflow
from dnoscanner.ports.execution import ExecutorOutcome, ExecutorResult
from tests.temporal_support import wait_for_approval

pytestmark = [pytest.mark.integration, pytest.mark.temporal]


class FixedClock:
    def __init__(self, value: datetime) -> None:
        self._value = value

    def now(self) -> datetime:
        return self._value

    def advance(self, seconds: int) -> None:
        self._value += timedelta(seconds=seconds)


class SuccessfulExecutor:
    def __init__(self) -> None:
        self.calls = 0

    async def execute(self, action: Action, attempt: int, context=None) -> ExecutorResult:
        self.calls += 1
        return ExecutorResult(
            outcome=ExecutorOutcome.SUCCEEDED,
            actual=Usage(requests=2),
            receipt="receipt-1",
            observation_id=ObservationId(new_id()),
        )


class BlockingExecutor:
    def __init__(self) -> None:
        self.calls = 0
        self.started = asyncio.Event()

    async def execute(self, action: Action, attempt: int, context=None) -> ExecutorResult:
        self.calls += 1
        self.started.set()
        await asyncio.Event().wait()


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def temporal_environment():
    environment = await WorkflowEnvironment.start_time_skipping(
        data_converter=pydantic_data_converter,
        download_dest_dir=".tmp/temporal-test-server",
    )
    yield environment
    await environment.shutdown()


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def local_temporal_environment():
    environment = await WorkflowEnvironment.start_local(
        data_converter=pydantic_data_converter,
        download_dest_dir=".tmp/temporal-dev-server",
        dev_server_log_level="error",
    )
    yield environment
    await environment.shutdown()


async def setup_service(scope: Scope, now: datetime):
    state = InMemoryState()
    workspace = Workspace.create("client")
    engagement = Engagement.create(workspace.id, "shop", scope, created_at=now)
    engagement = engagement.with_goals((Goal.create("Goal", "Proof"),), now).mark_ready(now).start(now)
    async with InMemoryUnitOfWork(state) as uow:
        await uow.workspaces.add(workspace.id, workspace)
        await uow.engagements.add(workspace.id, engagement)
        await uow.commit()
    clock = FixedClock(now)
    service = ActionService(lambda: InMemoryUnitOfWork(state), clock)
    budget = await service.create_budget(
        workspace.id,
        engagement.id,
        Usage(requests=5),
        actor="operator",
        correlation_id=uuid4(),
    )
    return state, service, clock, workspace, engagement, budget


def workflow_input(workspace: Workspace, engagement: Engagement, budget, now: datetime) -> IntentWorkflowInput:
    action = Action.create(
        engagement.id,
        IntentId(new_id()),
        ActionSpec.create("http.request", "https://example.com", {}, side_effecting=True),
        idempotency_key=uuid4().hex,
        created_at=now,
    )
    return IntentWorkflowInput(
        workspace_id=workspace.id,
        engagement_id=engagement.id,
        action=action,
        budget_id=budget.id,
        budget_version=budget.version,
        estimate=Usage(requests=2),
        origin=Origin.parse("https://example.com"),
        approval_timeout_seconds=30,
        approval_ttl_seconds=30,
    )


def activity_handlers(activities: CoreActivities):
    return [
        activities.prepare_action,
        activities.approve_action,
        activities.deny_action,
        activities.expire_approval,
        activities.cancel_action,
        activities.dispatch_action,
        activities.execute_action,
        activities.complete_action,
        activities.complete_intent,
    ]


@pytest.mark.asyncio(loop_scope="module")
async def test_temporal_approval_and_success(
    temporal_environment: WorkflowEnvironment, scope: Scope, now: datetime
) -> None:
    _, service, clock, workspace, engagement, budget = await setup_service(scope, now)
    executor = SuccessfulExecutor()
    activities = CoreActivities(service, executor, clock)
    task_queue = f"core-{uuid4()}"
    async with Worker(
        temporal_environment.client,
        task_queue=task_queue,
        workflows=[IntentWorkflow],
        activities=activity_handlers(activities),
    ):
        handle = await temporal_environment.client.start_workflow(
            IntentWorkflow.run,
            workflow_input(workspace, engagement, budget, now),
            id=f"intent-{uuid4()}",
            task_queue=task_queue,
        )
        await wait_for_approval(handle)
        receipt = await handle.execute_update(IntentWorkflow.approve, "operator", result_type=CommandReceipt)
        assert receipt.state.value == "applied"
        result = await handle.result()
        history = await handle.fetch_history()
        replayer = Replayer(
            workflows=[IntentWorkflow],
            data_converter=pydantic_data_converter,
        )
        replay = await replayer.replay_workflow(history)
        assert not replay.replay_failure

    assert result.state == ExecutionState.SUCCEEDED
    assert executor.calls == 1


@pytest.mark.asyncio(loop_scope="module")
async def test_temporal_approval_timeout_never_executes(
    temporal_environment: WorkflowEnvironment,
    scope: Scope,
    now: datetime,
) -> None:
    _, service, clock, workspace, engagement, budget = await setup_service(scope, now)
    executor = SuccessfulExecutor()
    activities = CoreActivities(service, executor, clock)
    task_queue = f"core-{uuid4()}"
    async with Worker(
        temporal_environment.client,
        task_queue=task_queue,
        workflows=[IntentWorkflow],
        activities=activity_handlers(activities),
    ):
        handle = await temporal_environment.client.start_workflow(
            IntentWorkflow.run,
            workflow_input(workspace, engagement, budget, now),
            id=f"intent-{uuid4()}",
            task_queue=task_queue,
        )
        await wait_for_approval(handle)
        clock.advance(31)
        result = await handle.result()

    assert result.state == ExecutionState.FAILED
    assert result.reason == "Approval expired"
    assert executor.calls == 0


@pytest.mark.asyncio(loop_scope="module")
async def test_budget_exhaustion_cancels_intent_without_execution(
    temporal_environment: WorkflowEnvironment,
    scope: Scope,
    now: datetime,
) -> None:
    state, service, clock, workspace, engagement, budget = await setup_service(scope, now)
    executor = SuccessfulExecutor()
    activities = CoreActivities(service, executor, clock)
    task_queue = f"core-{uuid4()}"
    input = workflow_input(workspace, engagement, budget, now).model_copy(update={"estimate": Usage(requests=6)})
    async with Worker(
        temporal_environment.client,
        task_queue=task_queue,
        workflows=[IntentWorkflow],
        activities=activity_handlers(activities),
    ):
        handle = await temporal_environment.client.start_workflow(
            IntentWorkflow.run,
            input,
            id=f"intent-{uuid4()}",
            task_queue=task_queue,
        )
        await wait_for_approval(handle)
        await handle.execute_update(IntentWorkflow.approve, "operator")
        result = await handle.result()
        history = await handle.fetch_history()
        replayer = Replayer(workflows=[IntentWorkflow], data_converter=pydantic_data_converter)
        replay = await replayer.replay_workflow(history)
        assert not replay.replay_failure

    assert result.state == ExecutionState.CANCELLED
    assert result.reason == "Budget limit would be exceeded"
    assert executor.calls == 0
    async with InMemoryUnitOfWork(state) as uow:
        execution = await uow.executions.get(workspace.id, result.execution_id)
        await uow.commit()
    assert execution is not None and execution.state == ExecutionState.CANCELLED


@pytest.mark.asyncio(loop_scope="module")
async def test_worker_restart_does_not_repeat_side_effect(
    local_temporal_environment: WorkflowEnvironment,
    scope: Scope,
    now: datetime,
) -> None:
    _, service, clock, workspace, engagement, budget = await setup_service(scope, now)
    executor = BlockingExecutor()
    activities = CoreActivities(service, executor, clock)
    task_queue = f"core-{uuid4()}"
    async with Worker(
        local_temporal_environment.client,
        task_queue=task_queue,
        workflows=[IntentWorkflow],
        activities=activity_handlers(activities),
    ):
        handle = await local_temporal_environment.client.start_workflow(
            IntentWorkflow.run,
            workflow_input(workspace, engagement, budget, now),
            id=f"intent-{uuid4()}",
            task_queue=task_queue,
        )
        await wait_for_approval(handle)
        await handle.execute_update(IntentWorkflow.approve, "operator")
        await asyncio.wait_for(executor.started.wait(), timeout=5)

    async with Worker(
        local_temporal_environment.client,
        task_queue=task_queue,
        workflows=[IntentWorkflow],
        activities=activity_handlers(activities),
    ):
        async with asyncio.timeout(30):
            result = await handle.result()

    assert result.state == ExecutionState.UNKNOWN_OUTCOME
    assert executor.calls == 1
