from __future__ import annotations

from datetime import timedelta
from typing import cast
from uuid import uuid4

from temporalio import activity, workflow
from temporalio.common import RetryPolicy

from dnoscanner.application.verification import VerificationResult, VerificationService
from dnoscanner.contracts.workflows import VerificationWorkflowInput


class VerificationActivities:
    def __init__(self, verification: VerificationService) -> None:
        self._verification = verification

    @activity.defn
    async def complete_verification(self, input: VerificationWorkflowInput) -> VerificationResult:
        return await self._verification.complete(
            input.workspace_id,
            input.run_id,
            input.expected_run_version,
            input.profile,
            actor=input.actor,
            correlation_id=uuid4(),
        )


@workflow.defn
class VerificationWorkflow:
    @workflow.run
    async def run(self, input: VerificationWorkflowInput) -> VerificationResult:
        workflow.patched("dnoscanner.verification.v1")
        return cast(
            VerificationResult,
            await workflow.execute_activity(
                "complete_verification",
                input,
                result_type=VerificationResult,
                start_to_close_timeout=timedelta(minutes=5),
                retry_policy=RetryPolicy(maximum_attempts=3),
            ),
        )
