from __future__ import annotations

import socket
from datetime import datetime

import pytest

from dnoscanner.domain.engagement import Scope
from dnoscanner.domain.execution import Action, ActionSpec
from dnoscanner.domain.ids import EngagementId, IntentId, ObservationId, new_id
from dnoscanner.infrastructure.execution.scoped import ExecutionScopeError, ScopedActionExecutor
from dnoscanner.ports.execution import ExecutorOutcome, ExecutorResult


class FixedClock:
    def __init__(self, value: datetime) -> None:
        self._value = value

    def now(self) -> datetime:
        return self._value


class Delegate:
    def __init__(self) -> None:
        self.calls = 0

    async def execute(self, action: Action, attempt: int, context=None) -> ExecutorResult:
        self.calls += 1
        return ExecutorResult(
            outcome=ExecutorOutcome.SUCCEEDED,
            receipt="receipt",
            observation_id=ObservationId(new_id()),
        )


def make_action(engagement_id: EngagementId, now: datetime) -> Action:
    return Action.create(
        engagement_id,
        IntentId(new_id()),
        ActionSpec.create("http.request", "https://example.com", {}),
        created_at=now,
    )


@pytest.mark.asyncio
async def test_executor_revalidates_and_records_allowed_address(
    scope: Scope,
    now: datetime,
    engagement_id: EngagementId,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args: [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("192.0.2.10", 443))],
    )
    delegate = Delegate()
    result = await ScopedActionExecutor(delegate, scope, clock=FixedClock(now)).execute(
        make_action(engagement_id, now), 1
    )

    assert delegate.calls == 1
    assert result.resolved_addresses[0].ip == "192.0.2.10"


@pytest.mark.asyncio
async def test_executor_stops_before_delegate_on_disallowed_address(
    scope: Scope,
    now: datetime,
    engagement_id: EngagementId,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args: [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("198.51.100.10", 443))],
    )
    delegate = Delegate()

    with pytest.raises(ExecutionScopeError, match="allowed networks"):
        await ScopedActionExecutor(delegate, scope, clock=FixedClock(now)).execute(make_action(engagement_id, now), 1)
    assert delegate.calls == 0
