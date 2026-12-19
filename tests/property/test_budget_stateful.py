from __future__ import annotations

from datetime import UTC, datetime

from hypothesis import HealthCheck, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule, run_state_machine_as_test

from dnoscanner.domain.budget import BudgetAccount, Usage
from dnoscanner.domain.errors import InvariantViolation
from dnoscanner.domain.ids import ActionId, new_id


class BudgetMachine(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.now = datetime(2026, 1, 1, tzinfo=UTC)
        self.account = BudgetAccount.create(new_id(), Usage(requests=10), created_at=self.now)
        self.reservations: dict[ActionId, int] = {}
        self.settled = 0

    @rule(amount=st.integers(min_value=1, max_value=12))
    def reserve(self, amount: int) -> None:
        action_id = ActionId(new_id())
        before = self.account
        try:
            self.account = self.account.reserve(action_id, Usage(requests=amount), self.now)
        except InvariantViolation:
            assert self.account == before
            assert amount + self.settled + sum(self.reservations.values()) > 10
        else:
            self.reservations[action_id] = amount

    @precondition(lambda self: bool(self.reservations))
    @rule(amount=st.integers(min_value=0, max_value=12))
    def settle(self, amount: int) -> None:
        action_id = next(iter(self.reservations))
        self.account = self.account.settle(action_id, Usage(requests=amount), self.now)
        self.settled += amount
        del self.reservations[action_id]

    @precondition(lambda self: bool(self.reservations))
    @rule()
    def release(self) -> None:
        action_id = next(iter(self.reservations))
        self.account = self.account.release(action_id, self.now)
        del self.reservations[action_id]

    @invariant()
    def conservation_and_limits(self) -> None:
        assert self.account.reserved.requests == sum(self.reservations.values())
        assert self.account.settled.requests == self.settled
        assert self.account.reserved.requests + self.account.settled.requests == self.settled + sum(
            self.reservations.values()
        )
        assert len(self.account.reservations) == len(self.reservations)
        assert {item.action_id for item in self.account.reservations} == set(self.reservations)


def test_budget_stateful_conservation() -> None:
    run_state_machine_as_test(
        BudgetMachine,
        settings=settings(suppress_health_check=(HealthCheck.too_slow,), max_examples=30),
    )
