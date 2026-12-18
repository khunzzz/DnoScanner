from __future__ import annotations

from temporalio.client import Client

from dnoscanner.contracts.workflows import AutonomousControl
from dnoscanner.domain.ids import EngagementId
from dnoscanner.infrastructure.temporal.autonomous import AutonomousWorkflow


class TemporalWatchControl:
    def __init__(self, client: Client, engagement_id: EngagementId) -> None:
        self._client = client
        self._engagement_id = engagement_id

    async def __call__(self, operation: AutonomousControl) -> str:
        handle = self._client.get_workflow_handle(f"autonomous-{self._engagement_id}")
        match operation:
            case AutonomousControl.PAUSE:
                return await handle.execute_update(AutonomousWorkflow.pause)
            case AutonomousControl.RESUME:
                return await handle.execute_update(AutonomousWorkflow.resume)
            case AutonomousControl.ABORT:
                return await handle.execute_update(AutonomousWorkflow.abort)
            case _:
                raise ValueError(f"Unsupported watch control: {operation}")
