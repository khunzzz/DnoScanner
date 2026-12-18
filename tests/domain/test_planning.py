from __future__ import annotations

from dataclasses import replace
from datetime import datetime

from dnoscanner.domain.budget import BudgetAccount, Usage
from dnoscanner.domain.coverage import CoverageRecord, ObservationBounds, WebCoverageCell
from dnoscanner.domain.engagement import Engagement, Goal, Scope
from dnoscanner.domain.ids import ActionId, AssetId, EvidenceId, WorkspaceId, new_id
from dnoscanner.domain.planning import (
    CompletionPolicy,
    CompletionStatus,
    NoWorkRecovery,
    PlanningState,
    RecoveryAction,
)


def ready_engagement(scope: Scope, now: datetime) -> Engagement:
    engagement = Engagement.create(WorkspaceId(new_id()), "shop", scope, created_at=now)
    engagement = engagement.with_goals((Goal.create("Access control", "Cross-role proof"),), now)
    return engagement.mark_ready(now).start(now)


def test_completion_requires_goal_and_coverage_evidence(scope: Scope, now: datetime, asset_id: AssetId) -> None:
    engagement = ready_engagement(scope, now)
    record = CoverageRecord.unexplored(
        engagement.id, WebCoverageCell(asset_id, "/orders/1", "GET", "user_a", "authorization")
    )
    policy = CompletionPolicy()

    incomplete = policy.evaluate(engagement, {}, (record,))
    assert incomplete.status == CompletionStatus.IN_PROGRESS

    evidence_id = EvidenceId(new_id())
    goal_id = engagement.goals[0].id
    covered = record.cover((evidence_id,), ObservationBounds(now, now))
    complete = policy.evaluate(engagement, {goal_id: (evidence_id,)}, (covered,))
    assert complete.status == CompletionStatus.COMPLETED


def test_completion_with_gaps_is_explicit(scope: Scope, now: datetime, asset_id: AssetId) -> None:
    engagement = ready_engagement(scope, now)
    record = CoverageRecord.unexplored(
        engagement.id, WebCoverageCell(asset_id, "/optional", "GET", "user_a", "informational")
    )
    record = replace(record, required=False)
    evidence_id = EvidenceId(new_id())

    decision = CompletionPolicy().evaluate(
        engagement,
        {engagement.goals[0].id: (evidence_id,)},
        (record,),
        completion_requested=True,
    )

    assert decision.status == CompletionStatus.COMPLETED_WITH_GAPS
    assert len(decision.gaps) == 1
    assert "/optional" in decision.gaps[0]


def test_budget_exhaustion_has_explicit_terminal_status(scope: Scope, now: datetime) -> None:
    engagement = ready_engagement(scope, now)
    budget = BudgetAccount.create(engagement.id, Usage(actions=1), created_at=now)
    action_id = ActionId(new_id())
    budget = budget.reserve(action_id, Usage(actions=1), now).settle(action_id, Usage(actions=1), now)

    decision = CompletionPolicy().evaluate(engagement, {}, (), budget=budget)

    assert decision.status == CompletionStatus.BUDGET_EXHAUSTED


def test_no_work_recovery_does_not_invent_success() -> None:
    recovery = NoWorkRecovery()

    decision = recovery.recover()

    assert decision.action == RecoveryAction.ASK_OPERATOR
    assert "blocker" in decision.reason


def test_no_work_recovery_prioritizes_pending_work_and_strategy_pivot() -> None:
    recovery = NoWorkRecovery()
    assert recovery.recover(pending_approvals=1).action == RecoveryAction.WAIT
    assert recovery.recover(has_negative_results=True).action == RecoveryAction.REVIEW_NEGATIVE_RESULTS
    assert recovery.recover(has_unsearched_artifacts=True).action == RecoveryAction.SEARCH_ARTIFACTS
    assert (
        recovery.recover(alternative_strategies_available=True, no_progress_rounds=2).action
        == RecoveryAction.CHANGE_STRATEGY
    )


def test_anti_stagnation_detects_repeated_actions_and_no_progress(scope: Scope, now: datetime) -> None:
    from dnoscanner.domain.common import Fingerprint

    state = PlanningState.create(ready_engagement(scope, now).id, created_at=now)
    fingerprint = Fingerprint.create("test", {"action": 1})
    state = state.record_execution(fingerprint, failed=False, polling=False, now=now)
    assert state.pivot_reasons() == ()

    state = state.record_execution(fingerprint, failed=False, polling=False, now=now)
    assert any("Repeated normalized action" in reason for reason in state.pivot_reasons())

    state_hash = Fingerprint.create("state", {"version": 1})
    state = state.record_round(state_hash, (), planner_called=True, new_facts=False, recovery_action=None, now=now)
    state = state.record_round(state_hash, (), planner_called=True, new_facts=False, recovery_action=None, now=now)
    assert any("two planning rounds" in reason for reason in state.pivot_reasons())

    state = state.record_round(state_hash, (), planner_called=True, new_facts=True, recovery_action=None, now=now)
    assert state.no_progress_rounds == 0
