from __future__ import annotations

from datetime import datetime
from uuid import uuid4

import pytest
from pydantic import ValidationError

from dnoscanner.contracts.events import EventEnvelope


def make_event(now: datetime) -> EventEnvelope:
    return EventEnvelope.create(
        event_type="engagement.started",
        schema_version=1,
        occurred_at=now,
        workspace_id=uuid4(),
        engagement_id=uuid4(),
        aggregate_type="engagement",
        aggregate_id=uuid4(),
        aggregate_version=2,
        actor="operator",
        correlation_id=uuid4(),
        payload={"state": "running", "reason": None},
    )


def test_event_envelope_has_canonical_round_trip(now: datetime) -> None:
    event = make_event(now)

    restored = EventEnvelope.model_validate_json(event.to_canonical_bytes())

    assert restored == event
    assert restored.payload_json == '{"reason":null,"state":"running"}'
    assert restored.to_canonical_bytes() == event.to_canonical_bytes()


def test_event_rejects_naive_timestamp(now: datetime) -> None:
    with pytest.raises(ValidationError, match="timezone-aware"):
        EventEnvelope.create(
            event_type="engagement.started",
            schema_version=1,
            occurred_at=now.replace(tzinfo=None),
            workspace_id=uuid4(),
            aggregate_type="engagement",
            aggregate_id=uuid4(),
            aggregate_version=1,
            actor="operator",
            correlation_id=uuid4(),
        )
