from __future__ import annotations

from typing import ClassVar

from temporalio.client import Client
from temporalio.service import RPCError, RPCStatusCode

from dnoscanner.contracts.events import EventEnvelope
from dnoscanner.contracts.workflows import AutonomousControl
from dnoscanner.domain.ids import EngagementId, WorkspaceId
from dnoscanner.infrastructure.temporal.autonomous import AutonomousWorkflow


class TemporalAutonomousControlGateway:
    def __init__(self, client: Client) -> None:
        self._client = client

    async def control(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        operation: AutonomousControl,
    ) -> str:
        del workspace_id
        return await TemporalWatchControl(self._client, engagement_id)(operation)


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


class TemporalEventPublisher:
    _WAKE_EVENTS: ClassVar[set[str]] = {
        "observation.recorded",
        "finding.candidate_created",
        "verification.completed",
        "intent.accepted",
        "intent.completed",
        "domain_pack.installed",
        "knowledge.hypothesis_created",
        "target_profile.updated",
    }

    def __init__(self, client: Client) -> None:
        self._client = client

    async def publish(self, event: EventEnvelope) -> None:
        if event.engagement_id is None or not self._should_wake(event.event_type):
            return
        handle = self._client.get_workflow_handle(f"autonomous-{event.engagement_id}")
        try:
            await handle.signal(AutonomousWorkflow.notify, event.event_type)
        except RPCError as exc:
            if exc.status == RPCStatusCode.NOT_FOUND:
                return
            raise

    @classmethod
    def _should_wake(cls, event_type: str) -> bool:
        return event_type in cls._WAKE_EVENTS or event_type.startswith("engagement.")
