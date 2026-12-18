from __future__ import annotations

from datetime import datetime

import pytest

from dnoscanner.domain.budget import BudgetAccount, Usage
from dnoscanner.domain.errors import InvalidTransition, InvariantViolation
from dnoscanner.domain.ids import ActionId, EngagementId, new_id


def test_budget_reserve_settle_and_release(engagement_id: EngagementId, now: datetime) -> None:
    first_action = ActionId(new_id())
    second_action = ActionId(new_id())
    account = BudgetAccount.create(engagement_id, Usage(actions=2, requests=10), created_at=now)
    account = account.reserve(first_action, Usage(actions=1, requests=5), now)
    account = account.reserve(second_action, Usage(actions=1, requests=5), now)

    with pytest.raises(InvariantViolation, match="would be exceeded"):
        account.reserve(ActionId(new_id()), Usage(actions=1), now)
    with pytest.raises(InvalidTransition, match="already has"):
        account.reserve(first_action, Usage(actions=1), now)

    account = account.settle(first_action, Usage(actions=1, requests=4), now)
    assert account.settled == Usage(actions=1, requests=4)
    assert account.reserved == Usage(actions=1, requests=5)
    account = account.release(second_action, now)
    assert account.reserved == Usage()
    assert account.reservations == ()


def test_actual_usage_can_exceed_estimate_and_blocks_future_reservations(
    engagement_id: EngagementId,
    now: datetime,
) -> None:
    action_id = ActionId(new_id())
    account = BudgetAccount.create(engagement_id, Usage(requests=5), created_at=now)
    account = account.reserve(action_id, Usage(requests=1), now)
    account = account.settle(action_id, Usage(requests=7), now)

    assert account.settled.requests == 7
    with pytest.raises(InvariantViolation, match="would be exceeded"):
        account.reserve(ActionId(new_id()), Usage(requests=1), now)


def test_release_requires_existing_reservation(engagement_id: EngagementId, now: datetime) -> None:
    account = BudgetAccount.create(engagement_id, Usage(actions=1), created_at=now)
    with pytest.raises(InvalidTransition, match="no active"):
        account.release(ActionId(new_id()), now)
