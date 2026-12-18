from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from enum import StrEnum

from pydantic.dataclasses import dataclass

from .common import Fingerprint, require_text, require_utc, utc_now
from .errors import InvalidTransition, InvariantViolation
from .execution import Action
from .ids import ActionId, ApprovalId, EngagementId, ExecutionId, ObservationId, new_id


class ExecutionState(StrEnum):
    INTENDED = "intended"
    APPROVED = "approved"
    DISPATCHED = "dispatched"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    UNKNOWN_OUTCOME = "unknown_outcome"


@dataclass(frozen=True, slots=True)
class ExecutionAttempt:
    number: int
    executor_id: str
    dispatched_at: datetime

    def __post_init__(self) -> None:
        if self.number < 1:
            raise InvariantViolation("Attempt number must be positive")
        require_text(self.executor_id, "executor ID")
        require_utc(self.dispatched_at, "dispatch time")


@dataclass(frozen=True, slots=True)
class ExecutionRecord:
    id: ExecutionId
    engagement_id: EngagementId
    action_id: ActionId
    idempotency_key: str
    action_hash: Fingerprint
    side_effecting: bool
    state: ExecutionState
    version: int
    created_at: datetime
    updated_at: datetime
    attempts: tuple[ExecutionAttempt, ...] = ()
    approval_id: ApprovalId | None = None
    observation_id: ObservationId | None = None
    executor_receipt: str | None = None
    close_reason: str | None = None

    def __post_init__(self) -> None:
        require_text(self.idempotency_key, "execution idempotency key")
        if self.version < 1:
            raise InvariantViolation("Execution version must be positive")
        require_utc(self.created_at, "execution creation time")
        require_utc(self.updated_at, "execution update time")
        if self.updated_at < self.created_at:
            raise InvariantViolation("Execution update cannot precede creation")
        numbers = [attempt.number for attempt in self.attempts]
        if numbers != list(range(1, len(numbers) + 1)):
            raise InvariantViolation("Execution attempts must be sequential")
        if self.state == ExecutionState.DISPATCHED and not self.attempts:
            raise InvariantViolation("Dispatched execution requires an attempt")
        if self.state == ExecutionState.UNKNOWN_OUTCOME and not self.side_effecting:
            raise InvariantViolation("Unknown outcome is reserved for side-effecting actions")
        if self.state == ExecutionState.SUCCEEDED and self.side_effecting and not self.executor_receipt:
            raise InvariantViolation("Side-effecting success requires an executor receipt")

    @classmethod
    def intend(cls, action: Action, *, created_at: datetime | None = None) -> ExecutionRecord:
        now = created_at or utc_now()
        return cls(
            ExecutionId(new_id()),
            action.engagement_id,
            action.id,
            action.idempotency_key,
            action.spec.fingerprint,
            action.spec.side_effecting,
            ExecutionState.INTENDED,
            1,
            now,
            now,
        )

    def attach_approval(self, approval_id: ApprovalId, now: datetime) -> ExecutionRecord:
        self._require_state(ExecutionState.INTENDED)
        if self.approval_id is not None:
            raise InvalidTransition("Execution already has an approval")
        return self._change(now, approval_id=approval_id)

    def approve(self, now: datetime) -> ExecutionRecord:
        self._require_state(ExecutionState.INTENDED)
        return self._change(now, state=ExecutionState.APPROVED)

    def mark_dispatched(self, executor_id: str, now: datetime) -> ExecutionRecord:
        self._require_state(ExecutionState.APPROVED)
        attempt = ExecutionAttempt(len(self.attempts) + 1, executor_id, now)
        return self._change(now, state=ExecutionState.DISPATCHED, attempts=(*self.attempts, attempt))

    def succeed(self, receipt: str, observation_id: ObservationId, now: datetime) -> ExecutionRecord:
        self._require_state(ExecutionState.DISPATCHED, ExecutionState.UNKNOWN_OUTCOME)
        if self.side_effecting:
            require_text(receipt, "executor receipt")
        return self._change(
            now,
            state=ExecutionState.SUCCEEDED,
            observation_id=observation_id,
            executor_receipt=receipt,
            close_reason=None,
        )

    def fail(self, reason: str, now: datetime) -> ExecutionRecord:
        self._require_state(ExecutionState.DISPATCHED, ExecutionState.UNKNOWN_OUTCOME)
        require_text(reason, "execution failure reason")
        return self._change(now, state=ExecutionState.FAILED, close_reason=reason)

    def reject(self, reason: str, now: datetime) -> ExecutionRecord:
        self._require_state(ExecutionState.INTENDED)
        require_text(reason, "execution rejection reason")
        return self._change(now, state=ExecutionState.FAILED, close_reason=reason)

    def cancel(self, reason: str, now: datetime) -> ExecutionRecord:
        self._require_state(ExecutionState.INTENDED, ExecutionState.APPROVED)
        require_text(reason, "execution cancellation reason")
        return self._change(now, state=ExecutionState.CANCELLED, close_reason=reason)

    def mark_unknown(self, reason: str, now: datetime) -> ExecutionRecord:
        self._require_state(ExecutionState.DISPATCHED)
        if not self.side_effecting:
            raise InvalidTransition("Non-side-effecting action cannot have an unknown outcome")
        require_text(reason, "unknown outcome reason")
        return self._change(now, state=ExecutionState.UNKNOWN_OUTCOME, close_reason=reason)

    def _require_state(self, *states: ExecutionState) -> None:
        if self.state not in states:
            raise InvalidTransition(f"Execution {self.id} must be in {states}; current state is {self.state}")

    def _change(self, now: datetime, **changes: object) -> ExecutionRecord:
        require_utc(now, "now")
        if now < self.updated_at:
            raise InvariantViolation("Execution time cannot move backwards")
        return replace(self, **changes, version=self.version + 1, updated_at=now)  # type: ignore[arg-type]
