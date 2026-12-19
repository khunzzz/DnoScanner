from __future__ import annotations

from datetime import datetime
from pathlib import Path
from uuid import uuid4

import pytest
import pytest_asyncio
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from dnoscanner.contracts.workflows import VerificationWorkflowInput
from dnoscanner.domain.engagement import Scope
from dnoscanner.domain.finding import VerificationState
from dnoscanner.domain.ids import AssetId
from dnoscanner.domain.verification import VerificationProfile
from dnoscanner.infrastructure.temporal.verification import VerificationActivities, VerificationWorkflow
from tests.application.test_verification import FakeVerifier, setup

pytestmark = [pytest.mark.integration, pytest.mark.temporal]


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def temporal_environment():
    environment = await WorkflowEnvironment.start_time_skipping(
        data_converter=pydantic_data_converter,
        download_dest_dir=".tmp/temporal-test-server",
    )
    yield environment
    await environment.shutdown()


@pytest.mark.asyncio(loop_scope="module")
async def test_durable_independent_verification(
    temporal_environment: WorkflowEnvironment,
    scope: Scope,
    now: datetime,
    asset_id: AssetId,
    tmp_path: Path,
) -> None:
    verifier = FakeVerifier()
    service, engagement, finding, _ = await setup(scope, now, asset_id, tmp_path, verifier)
    run = await service.start_validation(
        engagement.workspace_id,
        finding.id,
        "build-1",
        actor="verifier",
        correlation_id=uuid4(),
    )
    activities = VerificationActivities(service)
    task_queue = f"verification-{uuid4()}"
    async with Worker(
        temporal_environment.client,
        task_queue=task_queue,
        workflows=[VerificationWorkflow],
        activities=[activities.complete_verification],
    ):
        handle = await temporal_environment.client.start_workflow(
            VerificationWorkflow.run,
            VerificationWorkflowInput(
                workspace_id=engagement.workspace_id,
                run_id=run.id,
                expected_run_version=run.version,
                profile=VerificationProfile("generic", 1),
            ),
            id=f"verification-{uuid4()}",
            task_queue=task_queue,
        )
        result = await handle.result()

    assert result.finding.verification == VerificationState.CONFIRMED
    assert result.verifier_called
    assert len(verifier.contexts) == 1
