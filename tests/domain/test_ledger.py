from __future__ import annotations

from datetime import datetime

import pytest

from dnoscanner.domain.errors import InvalidTransition, InvariantViolation
from dnoscanner.domain.execution import Action, ActionSpec
from dnoscanner.domain.ids import EngagementId, IntentId, ObservationId, new_id
from dnoscanner.domain.ledger import ExecutionRecord, ExecutionState


def make_action(engagement_id: EngagementId, now: datetime, *, side_effecting: bool = True) -> Action:
    return Action.create(
        engagement_id,
        IntentId(new_id()),
        ActionSpec.create("http.request", "https://example.com", {}, side_effecting=side_effecting),
        idempotency_key="request-1",
        created_at=now,
    )


def test_execution_ledger_happy_path(engagement_id: EngagementId, now: datetime) -> None:
    action = make_action(engagement_id, now)
    execution = ExecutionRecord.intend(action, created_at=now)
    execution = execution.approve(now).mark_dispatched("worker-a", now)
    observation_id = ObservationId(new_id())
    execution = execution.succeed("receipt-1", observation_id, now)

    assert execution.state == ExecutionState.SUCCEEDED
    assert execution.executor_receipt == "receipt-1"
    assert execution.observation_id == observation_id
    assert len(execution.attempts) == 1


def test_side_effecting_success_requires_receipt(engagement_id: EngagementId, now: datetime) -> None:
    execution = ExecutionRecord.intend(make_action(engagement_id, now), created_at=now)
    execution = execution.approve(now).mark_dispatched("worker-a", now)

    with pytest.raises(InvariantViolation, match="receipt"):
        execution.succeed("", ObservationId(new_id()), now)


def test_unknown_outcome_requires_reconciliation_not_redispatch(engagement_id: EngagementId, now: datetime) -> None:
    execution = ExecutionRecord.intend(make_action(engagement_id, now), created_at=now)
    execution = execution.approve(now).mark_dispatched("worker-a", now)
    execution = execution.mark_unknown("Connection lost after request", now)

    assert execution.state == ExecutionState.UNKNOWN_OUTCOME
    with pytest.raises(InvalidTransition):
        execution.mark_dispatched("worker-b", now)

    reconciled = execution.succeed("late-receipt", ObservationId(new_id()), now)
    assert reconciled.state == ExecutionState.SUCCEEDED


def test_non_side_effecting_action_cannot_be_unknown(engagement_id: EngagementId, now: datetime) -> None:
    execution = ExecutionRecord.intend(make_action(engagement_id, now, side_effecting=False), created_at=now)
    execution = execution.approve(now).mark_dispatched("worker-a", now)

    with pytest.raises(InvalidTransition, match="Non-side-effecting"):
        execution.mark_unknown("Timeout", now)
