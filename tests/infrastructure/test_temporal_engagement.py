from __future__ import annotations

import asyncio
from datetime import datetime
from uuid import uuid4

import pytest
import pytest_asyncio
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from dnoscanner.contracts.workflows import (
    EngagementWorkflowInput,
    EngagementWorkflowResult,
)
from dnoscanner.domain.engagement import EngagementState, Scope
from dnoscanner.domain.ledger import ExecutionState
from dnoscanner.infrastructure.temporal.activities import CoreActivities
from dnoscanner.infrastructure.temporal.engagement import EngagementWorkflow
from dnoscanner.infrastructure.temporal.workflows import IntentWorkflow

from .test_temporal_workflows import (
    SuccessfulExecutor,
    activity_handlers,
    setup_service,
    wait_for_approval,
    workflow_input,
)

pytestmark = [pytest.mark.integration, pytest.mark.temporal]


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


@pytest.mark.asyncio(loop_scope="module")
async def test_engagement_workflow_runs_child_intent_to_completion(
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
        workflows=[EngagementWorkflow, IntentWorkflow],
        activities=activity_handlers(activities),
    ):
        handle = await temporal_environment.client.start_workflow(
            EngagementWorkflow.run,
            EngagementWorkflowInput(workspace_id=workspace.id, engagement_id=engagement.id),
            id=f"engagement-{uuid4()}",
            task_queue=task_queue,
        )
        child_input = workflow_input(workspace, engagement, budget, now)
        child_id = f"intent-{child_input.action.id}"
        await handle.execute_update(EngagementWorkflow.submit_intent, child_input)
        child = temporal_environment.client.get_workflow_handle(child_id)
        await wait_for_approval(child)
        await child.execute_update(IntentWorkflow.approve, "operator")
        await handle.execute_update(EngagementWorkflow.complete)
        async with asyncio.timeout(20):
            result: EngagementWorkflowResult = await handle.result()
        status = await handle.query(EngagementWorkflow.status)

    assert result.state == EngagementState.COMPLETED
    assert result.completed_intents == 1, (result, status)
    assert result.failed_intents == 0
    assert result.unknown_intents == 0
    assert executor.calls == 1
    assert status.child_states[child_id] == ExecutionState.SUCCEEDED.value


@pytest.mark.asyncio(loop_scope="module")
async def test_engagement_continue_as_new_preserves_compact_counts(
    local_temporal_environment: WorkflowEnvironment,
    scope: Scope,
    now: datetime,
) -> None:
    temporal_environment = local_temporal_environment
    _, service, clock, workspace, engagement, _ = await setup_service(scope, now)
    executor = SuccessfulExecutor()
    activities = CoreActivities(service, executor, clock)
    task_queue = f"core-{uuid4()}"
    async with Worker(
        temporal_environment.client,
        task_queue=task_queue,
        workflows=[EngagementWorkflow, IntentWorkflow],
        activities=activity_handlers(activities),
    ):
        handle = await temporal_environment.client.start_workflow(
            EngagementWorkflow.run,
            EngagementWorkflowInput(
                workspace_id=workspace.id,
                engagement_id=engagement.id,
                completed_intents=1000,
                generation_events=1000,
            ),
            id=f"engagement-{uuid4()}",
            task_queue=task_queue,
        )
        await handle.execute_update(EngagementWorkflow.complete)
        for _ in range(200):
            status = await handle.query(EngagementWorkflow.status)
            if status.generation == 2:
                break
            await asyncio.sleep(0.02)
        else:
            raise AssertionError("Continue-As-New did not create generation 2")
        await handle.execute_update(EngagementWorkflow.complete)
        async with asyncio.timeout(10):
            result: EngagementWorkflowResult = await handle.result()

    assert result.state == EngagementState.COMPLETED
    assert result.completed_intents == 1000
    assert result.generation == 2
    assert executor.calls == 0
