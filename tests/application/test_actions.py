from __future__ import annotations

from datetime import datetime, timedelta
from uuid import uuid4

import pytest

from dnoscanner.application.actions import ActionService, BudgetExceeded, PolicyDenied
from dnoscanner.domain.budget import Usage
from dnoscanner.domain.engagement import Engagement, Goal, Origin, Scope, Workspace
from dnoscanner.domain.errors import InvalidTransition
from dnoscanner.domain.execution import Action, ActionSpec
from dnoscanner.domain.ids import BudgetId, EngagementId, IntentId, ObservationId, new_id
from dnoscanner.domain.ledger import ExecutionState
from dnoscanner.domain.policy import DecisionKind
from dnoscanner.infrastructure.persistence.memory import InMemoryState, InMemoryUnitOfWork


class FixedClock:
    def __init__(self, value: datetime) -> None:
        self._value = value

    def now(self) -> datetime:
        return self._value


async def setup_running(scope: Scope, now: datetime):
    state = InMemoryState()
    workspace = Workspace.create("client")
    engagement = Engagement.create(workspace.id, "shop", scope, created_at=now)
    engagement = engagement.with_goals((Goal.create("Goal", "Proof"),), now)
    engagement = engagement.mark_ready(now).start(now)
    async with InMemoryUnitOfWork(state) as uow:
        await uow.workspaces.add(workspace.id, workspace)
        await uow.engagements.add(workspace.id, engagement)
        await uow.commit()
    service = ActionService(lambda: InMemoryUnitOfWork(state), FixedClock(now))
    return state, service, workspace, engagement


def make_action(engagement_id: EngagementId, now: datetime, *, side_effecting: bool = True) -> Action:
    return Action.create(
        engagement_id,
        IntentId(new_id()),
        ActionSpec.create("http.request", "https://example.com", {}, side_effecting=side_effecting),
        idempotency_key=uuid4().hex,
        created_at=now,
    )


async def prepare_approved_action(service: ActionService, workspace: Workspace, engagement: Engagement, now: datetime):
    action = make_action(engagement.id, now)
    prepared = await service.prepare(
        workspace.id,
        engagement.id,
        action,
        approval_expires_at=now + timedelta(minutes=5),
        origin=Origin.parse("https://example.com"),
        actor="agent",
        correlation_id=uuid4(),
    )
    assert prepared.approval is not None
    prepared = await service.approve(
        workspace.id,
        engagement.id,
        prepared.execution.id,
        prepared.approval.id,
        prepared.execution.version,
        prepared.approval.version,
        actor="operator",
        correlation_id=uuid4(),
    )
    return prepared


@pytest.mark.asyncio
async def test_action_full_lifecycle_is_idempotent(scope: Scope, now: datetime) -> None:
    state, service, workspace, engagement = await setup_running(scope, now)
    budget = await service.create_budget(
        workspace.id,
        engagement.id,
        Usage(requests=5),
        actor="operator",
        correlation_id=uuid4(),
    )
    action = make_action(engagement.id, now)
    prepared = await service.prepare(
        workspace.id,
        engagement.id,
        action,
        approval_expires_at=now + timedelta(minutes=5),
        origin=Origin.parse("https://example.com"),
        actor="agent",
        correlation_id=uuid4(),
    )
    assert prepared.decision.kind == DecisionKind.ASK
    assert prepared.approval is not None

    retried = await service.prepare(
        workspace.id,
        engagement.id,
        action,
        approval_expires_at=now + timedelta(minutes=5),
        origin=Origin.parse("https://example.com"),
        actor="agent",
        correlation_id=uuid4(),
    )
    assert retried.execution.id == prepared.execution.id
    assert retried.approval is not None and retried.approval.id == prepared.approval.id

    prepared = await service.approve(
        workspace.id,
        engagement.id,
        prepared.execution.id,
        prepared.approval.id,
        prepared.execution.version,
        prepared.approval.version,
        actor="operator",
        correlation_id=uuid4(),
    )
    dispatch = await service.mark_dispatched(
        workspace.id,
        engagement.id,
        prepared.execution.id,
        prepared.execution.version,
        budget.id,
        budget.version,
        Usage(requests=2),
        "worker-a",
        origin=Origin.parse("https://example.com"),
        actor="worker",
        correlation_id=uuid4(),
    )
    event_count = len(state.events)
    retry = await service.mark_dispatched(
        workspace.id,
        engagement.id,
        dispatch.execution.id,
        dispatch.execution.version,
        budget.id,
        budget.version + 1,
        Usage(requests=2),
        "worker-a",
        origin=Origin.parse("https://example.com"),
        actor="worker",
        correlation_id=uuid4(),
    )
    assert retry.execution == dispatch.execution
    assert len(state.events) == event_count

    observation_id = ObservationId(new_id())
    succeeded = await service.record_success(
        workspace.id,
        dispatch.execution.id,
        dispatch.execution.version,
        budget.id,
        budget.version + 1,
        Usage(requests=2),
        "receipt-1",
        observation_id,
        actor="worker",
        correlation_id=uuid4(),
    )
    assert succeeded.state == ExecutionState.SUCCEEDED

    repeated = await service.record_success(
        workspace.id,
        succeeded.id,
        succeeded.version,
        budget.id,
        budget.version + 2,
        Usage(requests=2),
        "receipt-1",
        observation_id,
        actor="worker",
        correlation_id=uuid4(),
    )
    assert repeated == succeeded
    async with InMemoryUnitOfWork(state) as uow:
        account = await uow.budgets.get(workspace.id, budget.id)
        assert account is not None and account.settled.requests == 2
        assert account.reserved == Usage()
        await uow.commit()


@pytest.mark.asyncio
async def test_unknown_outcome_keeps_budget_and_requires_receipt(scope: Scope, now: datetime) -> None:
    _, service, workspace, engagement = await setup_running(scope, now)
    budget = await service.create_budget(
        workspace.id,
        engagement.id,
        Usage(requests=5),
        actor="operator",
        correlation_id=uuid4(),
    )
    prepared = await prepare_approved_action(service, workspace, engagement, now)
    dispatch = await service.mark_dispatched(
        workspace.id,
        engagement.id,
        prepared.execution.id,
        prepared.execution.version,
        budget.id,
        budget.version,
        Usage(requests=2),
        "worker-a",
        origin=Origin.parse("https://example.com"),
        actor="worker",
        correlation_id=uuid4(),
    )
    unknown = await service.mark_unknown(
        workspace.id,
        dispatch.execution.id,
        dispatch.execution.version,
        "Connection lost",
        actor="worker",
        correlation_id=uuid4(),
    )
    assert unknown.state == ExecutionState.UNKNOWN_OUTCOME

    with pytest.raises(InvalidTransition):
        await service.mark_dispatched(
            workspace.id,
            engagement.id,
            unknown.id,
            unknown.version,
            budget.id,
            budget.version + 1,
            Usage(requests=2),
            "worker-b",
            origin=Origin.parse("https://example.com"),
            actor="worker",
            correlation_id=uuid4(),
        )

    reconciled = await service.record_success(
        workspace.id,
        unknown.id,
        unknown.version,
        budget.id,
        budget.version + 1,
        Usage(requests=2),
        "late-receipt",
        ObservationId(new_id()),
        actor="reconciler",
        correlation_id=uuid4(),
    )
    assert reconciled.state == ExecutionState.SUCCEEDED


@pytest.mark.asyncio
async def test_out_of_scope_and_budget_excess_do_not_dispatch(scope: Scope, now: datetime) -> None:
    _, service, workspace, engagement = await setup_running(scope, now)
    with pytest.raises(PolicyDenied):
        await service.prepare(
            workspace.id,
            engagement.id,
            make_action(engagement.id, now),
            origin=Origin.parse("https://other.example"),
            actor="agent",
            correlation_id=uuid4(),
        )

    budget = await service.create_budget(
        workspace.id,
        engagement.id,
        Usage(requests=1),
        actor="operator",
        correlation_id=uuid4(),
    )
    prepared = await service.prepare(
        workspace.id,
        engagement.id,
        make_action(engagement.id, now, side_effecting=False),
        origin=Origin.parse("https://example.com"),
        actor="agent",
        correlation_id=uuid4(),
    )
    with pytest.raises(BudgetExceeded):
        await service.mark_dispatched(
            workspace.id,
            engagement.id,
            prepared.execution.id,
            prepared.execution.version,
            budget.id,
            budget.version,
            Usage(requests=2),
            "worker-a",
            origin=Origin.parse("https://example.com"),
            actor="worker",
            correlation_id=uuid4(),
        )


@pytest.mark.asyncio
async def test_denied_action_cannot_dispatch(scope: Scope, now: datetime) -> None:
    _, service, workspace, engagement = await setup_running(scope, now)
    action = make_action(engagement.id, now)
    prepared = await service.prepare(
        workspace.id,
        engagement.id,
        action,
        approval_expires_at=now + timedelta(minutes=5),
        origin=Origin.parse("https://example.com"),
        actor="agent",
        correlation_id=uuid4(),
    )
    assert prepared.approval is not None
    denied = await service.deny(
        workspace.id,
        engagement.id,
        prepared.execution.id,
        prepared.approval.id,
        prepared.execution.version,
        prepared.approval.version,
        actor="operator",
        correlation_id=uuid4(),
    )
    assert denied.state == ExecutionState.FAILED

    with pytest.raises(InvalidTransition):
        await service.mark_dispatched(
            workspace.id,
            engagement.id,
            denied.id,
            denied.version,
            BudgetId(new_id()),
            1,
            Usage(requests=1),
            "worker-a",
            origin=Origin.parse("https://example.com"),
            actor="worker",
            correlation_id=uuid4(),
        )
