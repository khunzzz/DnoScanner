from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from pydantic import ValidationError

from dnoscanner.domain.errors import InvalidTransition
from dnoscanner.domain.execution import ActionSpec, Intent, IntentState
from dnoscanner.domain.ids import AssetId, EngagementId


def test_action_fingerprint_uses_canonical_parameters() -> None:
    first = ActionSpec.create("http.request", "https://example.com", {"method": "GET", "headers": {"b": 2, "a": 1}})
    second = ActionSpec.create("http.request", "https://example.com", {"headers": {"a": 1, "b": 2}, "method": "GET"})

    assert first.fingerprint == second.fingerprint
    assert first.parameters_json == '{"headers":{"a":1,"b":2},"method":"GET"}'


def test_intent_execution_lifecycle(engagement_id: EngagementId, asset_id: AssetId, now: datetime) -> None:
    intent = Intent.propose(
        engagement_id,
        ActionSpec.create("probe", "example", {}),
        (asset_id,),
        created_at=now,
    )
    intent = intent.accept(now)
    intent = intent.lease("worker-a", now + timedelta(minutes=5), now)
    intent = intent.dispatch("worker-a", now)
    intent = intent.steer("operator", "Use the baseline", now)
    intent = intent.complete("worker-a", now)

    assert intent.state == IntentState.COMPLETED
    assert intent.lease_owner is None
    assert len(intent.steering) == 1
    with pytest.raises(InvalidTransition, match="terminal"):
        intent.steer("operator", "Too late", now)


def test_lease_expiry_requires_explicit_recovery(engagement_id: EngagementId, now: datetime) -> None:
    intent = Intent.propose(
        engagement_id,
        ActionSpec.create("probe", "example", {}),
        (),
        created_at=now,
    )
    intent = intent.accept(now).lease("worker-a", now + timedelta(seconds=1), now)

    with pytest.raises(InvalidTransition, match="expired"):
        intent.dispatch("worker-a", now + timedelta(seconds=2))

    recovered = intent.expire_lease(now + timedelta(seconds=2))
    assert recovered.state == IntentState.ACCEPTED
    assert recovered.lease_owner is None


def test_expired_lease_can_be_reacquired(engagement_id: EngagementId, now: datetime) -> None:
    intent = Intent.propose(
        engagement_id,
        ActionSpec.create("probe", "example", {}),
        (),
        created_at=now,
    )
    intent = intent.accept(now).lease("worker-a", now + timedelta(seconds=1), now)
    reacquired = intent.lease("worker-b", now + timedelta(minutes=1), now + timedelta(seconds=2))

    assert reacquired.lease_owner == "worker-b"
    assert reacquired.state == IntentState.LEASED


def test_action_parameters_must_be_canonical() -> None:
    with pytest.raises(ValidationError, match="canonical"):
        ActionSpec("probe", "example", '{"b":2,"a":1}')
