from __future__ import annotations

import asyncio

from temporalio.service import RPCError

from dnoscanner.contracts.workflows import IntentWorkflowStatus
from dnoscanner.infrastructure.temporal.workflows import IntentWorkflow


async def wait_for_approval(handle) -> IntentWorkflowStatus:
    for _ in range(200):
        try:
            status = await handle.query(IntentWorkflow.status)
        except RPCError:
            status = IntentWorkflowStatus()
        if status.approval_id is not None:
            return status
        await asyncio.sleep(0.01)
    raise AssertionError("Approval was not requested")
