from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest

from dnoscanner.contracts.events import EventEnvelope
from dnoscanner.infrastructure.temporal.autonomous import AutonomousWorkflow
from dnoscanner.infrastructure.temporal.control import TemporalEventPublisher


class FakeHandle:
    def __init__(self) -> None:
        self.signals = []

    async def signal(self, handler, reason: str) -> None:
        self.signals.append((handler, reason))


class FakeClient:
    def __init__(self) -> None:
        self.handle = FakeHandle()
        self.workflow_ids = []

    def get_workflow_handle(self, workflow_id: str) -> FakeHandle:
        self.workflow_ids.append(workflow_id)
        return self.handle


def make_event(event_type: str) -> EventEnvelope:
    engagement_id = uuid4()
    return EventEnvelope.create(
        event_type=event_type,
        schema_version=1,
        occurred_at=datetime.now(UTC),
        workspace_id=uuid4(),
        engagement_id=engagement_id,
        aggregate_type="observation",
        aggregate_id=uuid4(),
        aggregate_version=1,
        actor="test",
        correlation_id=uuid4(),
    )


@pytest.mark.asyncio
async def test_outbox_publisher_signals_only_meaningful_engagement_changes() -> None:
    client = FakeClient()
    publisher = TemporalEventPublisher(client)
    event = make_event("observation.recorded")

    await publisher.publish(event)
    await publisher.publish(make_event("planning.round_completed"))

    assert len(client.handle.signals) == 1
    assert client.handle.signals[0] == (AutonomousWorkflow.notify, "observation.recorded")
    assert client.workflow_ids == [f"autonomous-{event.engagement_id}"]
