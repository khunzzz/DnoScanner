from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from enum import StrEnum

from pydantic.dataclasses import dataclass

from .budget import BudgetAccount, Usage
from .common import Fingerprint, require_utc, utc_now
from .coverage import CoverageRecord, CoverageState, WebCoverageCell
from .engagement import Engagement, EngagementState
from .errors import InvariantViolation
from .ids import EngagementId, EvidenceId, GoalId, IntentId, PlanningId, new_id


class CompletionStatus(StrEnum):
    IN_PROGRESS = "in_progress"
    COMPLETED = "completed"
    COMPLETED_WITH_GAPS = "completed_with_gaps"
    BLOCKED = "blocked"
    DEGRADED = "degraded"
    BUDGET_EXHAUSTED = "budget_exhausted"
    ABORTED = "aborted"


@dataclass(frozen=True, slots=True)
class CompletionDecision:
    status: CompletionStatus
    reason: str
    gaps: tuple[str, ...] = ()
    blockers: tuple[str, ...] = ()


class CompletionPolicy:
    def evaluate(
        self,
        engagement: Engagement,
        goal_proofs: dict[GoalId, tuple[EvidenceId, ...]],
        coverage: tuple[CoverageRecord, ...],
        *,
        budget: BudgetAccount | None = None,
        pending_async: int = 0,
        pending_approvals: int = 0,
        active_leases: int = 0,
        providers_available: bool = True,
        capability_gaps: tuple[str, ...] = (),
        completion_requested: bool = False,
    ) -> CompletionDecision:
        if engagement.state == EngagementState.ABORTED:
            return CompletionDecision(CompletionStatus.ABORTED, "Engagement was aborted")
        gaps = tuple(self._coverage_gap(record) for record in coverage if self._is_gap(record))
        blockers = tuple(
            record.reason or self._coverage_gap(record) for record in coverage if record.state == CoverageState.BLOCKED
        )
        if pending_async or pending_approvals or active_leases:
            return CompletionDecision(
                CompletionStatus.BLOCKED,
                "Execution is waiting for async work, approvals, or leases",
                gaps,
                blockers,
            )
        if not providers_available:
            return CompletionDecision(CompletionStatus.DEGRADED, "Required providers are unavailable", gaps, blockers)
        if capability_gaps:
            return CompletionDecision(
                CompletionStatus.BLOCKED, "Required capabilities are missing", gaps, capability_gaps
            )
        if budget is not None and not budget.settled.add(budget.reserved).add(Usage(actions=1)).fits(budget.limits):
            return CompletionDecision(CompletionStatus.BUDGET_EXHAUSTED, "No budget remains for another action", gaps)

        unproven_goals = tuple(
            goal.statement for goal in engagement.goals if goal.required and not goal_proofs.get(goal.id)
        )
        required_gaps = tuple(
            self._coverage_gap(record) for record in coverage if record.required and self._is_gap(record)
        )
        if not unproven_goals and not gaps:
            return CompletionDecision(CompletionStatus.COMPLETED, "Required goals and coverage are proven")
        if completion_requested and not unproven_goals and not required_gaps:
            return CompletionDecision(
                CompletionStatus.COMPLETED_WITH_GAPS,
                "Goals are proven and residual coverage gaps are explicit",
                gaps,
                blockers,
            )
        reason_parts = []
        if unproven_goals:
            reason_parts.append("required goals lack evidence")
        if required_gaps:
            reason_parts.append("required coverage is incomplete")
        return CompletionDecision(
            CompletionStatus.IN_PROGRESS,
            "; ".join(reason_parts) or "Completion has not been requested",
            gaps,
            blockers + unproven_goals,
        )

    def _is_gap(self, record: CoverageRecord) -> bool:
        return record.state in {CoverageState.UNEXPLORED, CoverageState.BLOCKED}

    def _coverage_gap(self, record: CoverageRecord) -> str:
        cell = record.cell
        if isinstance(cell, WebCoverageCell):
            return f"{cell.asset_id}:{cell.endpoint}:{cell.method}:{cell.role}:{cell.risk_area}"
        return f"{cell.workflow}:{cell.transition}:{cell.role}:{cell.invariant}"


class RecoveryAction(StrEnum):
    WAIT = "wait"
    COVER_GAP = "cover_gap"
    REVIEW_NEGATIVE_RESULTS = "review_negative_results"
    SEARCH_ARTIFACTS = "search_artifacts"
    CHANGE_STRATEGY = "change_strategy"
    REQUEST_CAPABILITY = "request_capability"
    ASK_OPERATOR = "ask_operator"


@dataclass(frozen=True, slots=True)
class RecoveryDecision:
    action: RecoveryAction
    reason: str


class NoWorkRecovery:
    def recover(
        self,
        *,
        pending_async: int = 0,
        pending_approvals: int = 0,
        active_leases: int = 0,
        coverage: tuple[CoverageRecord, ...] = (),
        has_negative_results: bool = False,
        has_unsearched_artifacts: bool = False,
        alternative_strategies_available: bool = False,
        capability_gaps: tuple[str, ...] = (),
        no_progress_rounds: int = 0,
    ) -> RecoveryDecision:
        if pending_async or pending_approvals or active_leases:
            return RecoveryDecision(RecoveryAction.WAIT, "Wait for durable async work or operator approval")
        if any(record.state == CoverageState.UNEXPLORED for record in coverage):
            return RecoveryDecision(RecoveryAction.COVER_GAP, "Deterministic coverage gaps remain")
        if has_negative_results:
            return RecoveryDecision(RecoveryAction.REVIEW_NEGATIVE_RESULTS, "Review negative-result boundaries")
        if has_unsearched_artifacts:
            return RecoveryDecision(RecoveryAction.SEARCH_ARTIFACTS, "Search existing traces and artifacts")
        if no_progress_rounds >= 2 and alternative_strategies_available:
            return RecoveryDecision(
                RecoveryAction.CHANGE_STRATEGY, "Two rounds without new facts require a strategy pivot"
            )
        if capability_gaps:
            return RecoveryDecision(RecoveryAction.REQUEST_CAPABILITY, f"Capability required: {capability_gaps[0]}")
        return RecoveryDecision(
            RecoveryAction.ASK_OPERATOR, "No proven next action remains; provide a concrete blocker to the operator"
        )


@dataclass(frozen=True, slots=True)
class GoalProof:
    goal_id: GoalId
    evidence_ids: tuple[EvidenceId, ...]
    recorded_at: datetime

    def __post_init__(self) -> None:
        if not self.evidence_ids:
            raise InvariantViolation("Goal proof requires evidence")
        require_utc(self.recorded_at, "goal proof time")


@dataclass(frozen=True, slots=True)
class CountedFingerprint:
    fingerprint: Fingerprint
    count: int

    def __post_init__(self) -> None:
        if self.count < 1:
            raise InvariantViolation("Fingerprint count must be positive")


@dataclass(frozen=True, slots=True)
class PlanningRound:
    number: int
    state_hash: Fingerprint
    accepted_intent_ids: tuple[IntentId, ...]
    planner_called: bool
    new_facts: bool
    recovery_action: RecoveryAction | None
    recorded_at: datetime

    def __post_init__(self) -> None:
        if self.number < 1:
            raise InvariantViolation("Planning round number must be positive")
        require_utc(self.recorded_at, "planning round time")


@dataclass(frozen=True, slots=True)
class PlanningState:
    id: PlanningId
    engagement_id: EngagementId
    goal_proofs: tuple[GoalProof, ...]
    rounds: tuple[PlanningRound, ...]
    action_counts: tuple[CountedFingerprint, ...]
    failure_counts: tuple[CountedFingerprint, ...]
    poll_counts: tuple[CountedFingerprint, ...]
    version: int
    created_at: datetime
    updated_at: datetime
    last_state_hash: Fingerprint | None = None
    last_evidence_hash: Fingerprint | None = None
    no_progress_rounds: int = 0

    def __post_init__(self) -> None:
        if self.version < 1 or self.no_progress_rounds < 0:
            raise InvariantViolation("Planning versions and progress counters are invalid")
        require_utc(self.created_at, "planning creation time")
        require_utc(self.updated_at, "planning update time")
        if len({proof.goal_id for proof in self.goal_proofs}) != len(self.goal_proofs):
            raise InvariantViolation("Goal proofs must be unique")
        if self.last_state_hash is None and self.rounds:
            raise InvariantViolation("Planning rounds require a state hash")

    @classmethod
    def create(cls, engagement_id: EngagementId, *, created_at: datetime | None = None) -> PlanningState:
        now = created_at or utc_now()
        return cls(PlanningId(new_id()), engagement_id, (), (), (), (), (), 1, now, now)

    def record_goal_proof(
        self,
        goal_id: GoalId,
        evidence_ids: tuple[EvidenceId, ...],
        now: datetime,
    ) -> PlanningState:
        proof = GoalProof(goal_id, evidence_ids, now)
        proofs = tuple(existing for existing in self.goal_proofs if existing.goal_id != goal_id)
        return self._change(now, goal_proofs=(*proofs, proof))

    def should_plan(self, state_hash: Fingerprint) -> bool:
        return self.last_state_hash != state_hash

    def record_round(
        self,
        state_hash: Fingerprint,
        accepted_intent_ids: tuple[IntentId, ...],
        *,
        planner_called: bool,
        new_facts: bool,
        recovery_action: RecoveryAction | None,
        evidence_hash: Fingerprint | None = None,
        now: datetime,
    ) -> PlanningState:
        round_record = PlanningRound(
            len(self.rounds) + 1,
            state_hash,
            accepted_intent_ids,
            planner_called,
            new_facts,
            recovery_action,
            now,
        )
        return self._change(
            now,
            last_state_hash=state_hash,
            last_evidence_hash=evidence_hash or state_hash,
            rounds=(*self.rounds, round_record),
            no_progress_rounds=0 if new_facts else self.no_progress_rounds + 1,
        )

    def record_execution(
        self,
        fingerprint: Fingerprint,
        *,
        failed: bool,
        polling: bool,
        now: datetime,
    ) -> PlanningState:
        return self._change(
            now,
            action_counts=self._increment(self.action_counts, fingerprint),
            failure_counts=self._increment(self.failure_counts, fingerprint) if failed else self.failure_counts,
            poll_counts=self._increment(self.poll_counts, fingerprint) if polling else self.poll_counts,
        )

    def pivot_reasons(self) -> tuple[str, ...]:
        reasons = []
        if self.no_progress_rounds >= 2:
            reasons.append("No new facts in two planning rounds")
        if any(item.count >= 2 for item in self.action_counts):
            reasons.append("Repeated normalized action fingerprint")
        if any(item.count >= 2 for item in self.failure_counts):
            reasons.append("Repeated tool failure fingerprint")
        if any(item.count >= 2 for item in self.poll_counts):
            reasons.append("Poll or sleep loop detected")
        return tuple(reasons)

    def _increment(
        self,
        items: tuple[CountedFingerprint, ...],
        fingerprint: Fingerprint,
    ) -> tuple[CountedFingerprint, ...]:
        updated = []
        found = False
        for item in items:
            if item.fingerprint == fingerprint:
                updated.append(CountedFingerprint(fingerprint, item.count + 1))
                found = True
            else:
                updated.append(item)
        if not found:
            updated.append(CountedFingerprint(fingerprint, 1))
        return tuple(updated)

    def _change(self, now: datetime, **changes: object) -> PlanningState:
        require_utc(now, "now")
        if now < self.updated_at:
            raise InvariantViolation("Planning time cannot move backwards")
        return replace(self, **changes, version=self.version + 1, updated_at=now)  # type: ignore[arg-type]
