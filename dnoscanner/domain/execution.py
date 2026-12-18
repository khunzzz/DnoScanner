from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic.dataclasses import dataclass

from .common import Fingerprint, canonical_json, require_text, require_utc, utc_now
from .errors import InvalidTransition, InvariantViolation
from .ids import (
    ActionId,
    AssetId,
    EngagementId,
    EvidenceId,
    HypothesisId,
    IntentId,
    ObservationId,
    new_id,
)


@dataclass(frozen=True, slots=True)
class ActionSpec:
    kind: str
    target: str
    parameters_json: str
    side_effecting: bool = False
    approval_exempt: bool = False

    def __post_init__(self) -> None:
        require_text(self.kind, "action kind")
        require_text(self.target, "action target")
        try:
            value = json.loads(self.parameters_json)
        except json.JSONDecodeError as exc:
            raise InvariantViolation("Action parameters must be valid JSON") from exc
        if not isinstance(value, dict) or canonical_json(value) != self.parameters_json:
            raise InvariantViolation("Action parameters must be a canonical JSON object")

    @classmethod
    def create(
        cls,
        kind: str,
        target: str,
        parameters: dict[str, Any],
        *,
        side_effecting: bool = False,
        approval_exempt: bool = False,
    ) -> ActionSpec:
        return cls(kind, target, canonical_json(parameters), side_effecting, approval_exempt)

    @property
    def parameters(self) -> dict[str, Any]:
        value = json.loads(self.parameters_json)
        if not isinstance(value, dict):
            raise InvariantViolation("Action parameters must be an object")
        return value

    @property
    def fingerprint(self) -> Fingerprint:
        return Fingerprint.create(
            "dnoscanner.action.v1",
            {
                "kind": self.kind,
                "target": self.target,
                "parameters": self.parameters,
                "side_effecting": self.side_effecting,
                "approval_exempt": self.approval_exempt,
            },
        )


@dataclass(frozen=True, slots=True)
class Action:
    id: ActionId
    engagement_id: EngagementId
    intent_id: IntentId
    spec: ActionSpec
    idempotency_key: str
    created_at: datetime

    def __post_init__(self) -> None:
        require_text(self.idempotency_key, "action idempotency key")
        require_utc(self.created_at, "action creation time")

    @classmethod
    def create(
        cls,
        engagement_id: EngagementId,
        intent_id: IntentId,
        spec: ActionSpec,
        *,
        idempotency_key: str | None = None,
        created_at: datetime | None = None,
    ) -> Action:
        return cls(
            ActionId(new_id()),
            engagement_id,
            intent_id,
            spec,
            idempotency_key or new_id().hex,
            created_at or utc_now(),
        )


class IntentState(StrEnum):
    PROPOSED = "proposed"
    ACCEPTED = "accepted"
    LEASED = "leased"
    DISPATCHED = "dispatched"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass(frozen=True, slots=True)
class SteeringNote:
    actor: str
    text: str
    created_at: datetime

    def __post_init__(self) -> None:
        require_text(self.actor, "steering actor")
        require_text(self.text, "steering text")
        require_utc(self.created_at, "steering time")


@dataclass(frozen=True, slots=True)
class Intent:
    id: IntentId
    engagement_id: EngagementId
    hypothesis_id: HypothesisId | None
    action: ActionSpec
    asset_ids: tuple[AssetId, ...]
    state: IntentState
    version: int
    created_at: datetime
    updated_at: datetime
    lease_owner: str | None = None
    lease_expires_at: datetime | None = None
    steering: tuple[SteeringNote, ...] = ()
    close_reason: str | None = None

    def __post_init__(self) -> None:
        if self.version < 1:
            raise InvariantViolation("Intent version must be positive")
        require_utc(self.created_at, "intent creation time")
        require_utc(self.updated_at, "intent update time")
        if self.updated_at < self.created_at:
            raise InvariantViolation("Intent update cannot precede creation")
        if len(set(self.asset_ids)) != len(self.asset_ids):
            raise InvariantViolation("Intent assets must be unique")
        if (self.lease_owner is None) != (self.lease_expires_at is None):
            raise InvariantViolation("Lease owner and expiry must be set together")
        if self.lease_expires_at is not None:
            require_utc(self.lease_expires_at, "lease expiry")
        if self.state in {IntentState.LEASED, IntentState.DISPATCHED} and self.lease_owner is None:
            raise InvariantViolation("Active execution requires a lease")

    @classmethod
    def propose(
        cls,
        engagement_id: EngagementId,
        action: ActionSpec,
        asset_ids: tuple[AssetId, ...],
        *,
        hypothesis_id: HypothesisId | None = None,
        created_at: datetime | None = None,
    ) -> Intent:
        now = created_at or utc_now()
        return cls(
            IntentId(new_id()),
            engagement_id,
            hypothesis_id,
            action,
            asset_ids,
            IntentState.PROPOSED,
            1,
            now,
            now,
        )

    @property
    def terminal(self) -> bool:
        return self.state in {IntentState.COMPLETED, IntentState.FAILED, IntentState.CANCELLED}

    def accept(self, now: datetime) -> Intent:
        self._require_state(IntentState.PROPOSED)
        return self._transition(IntentState.ACCEPTED, now)

    def lease(self, owner: str, expires_at: datetime, now: datetime) -> Intent:
        require_text(owner, "lease owner")
        require_utc(expires_at, "lease expiry")
        require_utc(now, "now")
        if expires_at <= now:
            raise InvariantViolation("Lease expiry must be in the future")
        if self.state == IntentState.LEASED and self.lease_expires_at is not None and self.lease_expires_at <= now:
            self = self.expire_lease(now)
        self._require_state(IntentState.ACCEPTED)
        return self._change(
            now,
            state=IntentState.LEASED,
            lease_owner=owner,
            lease_expires_at=expires_at,
            close_reason=None,
        )

    def expire_lease(self, now: datetime) -> Intent:
        self._require_state(IntentState.LEASED)
        if self.lease_expires_at is None or self.lease_expires_at > now:
            raise InvalidTransition("Only an expired lease can be released")
        return self._change(
            now,
            state=IntentState.ACCEPTED,
            lease_owner=None,
            lease_expires_at=None,
        )

    def dispatch(self, owner: str, now: datetime) -> Intent:
        self._require_state(IntentState.LEASED)
        self._assert_lease(owner, now)
        return self._transition(IntentState.DISPATCHED, now)

    def complete(self, owner: str, now: datetime) -> Intent:
        self._require_state(IntentState.DISPATCHED)
        self._assert_lease(owner, now)
        return self._change(
            now,
            state=IntentState.COMPLETED,
            lease_owner=None,
            lease_expires_at=None,
        )

    def fail(self, owner: str, reason: str, now: datetime) -> Intent:
        self._require_state(IntentState.DISPATCHED)
        self._assert_lease(owner, now)
        require_text(reason, "failure reason")
        return self._change(
            now,
            state=IntentState.FAILED,
            lease_owner=None,
            lease_expires_at=None,
            close_reason=reason,
        )

    def cancel(self, reason: str, now: datetime) -> Intent:
        if self.terminal:
            raise InvalidTransition(f"Cannot cancel terminal intent in {self.state}")
        require_text(reason, "cancellation reason")
        return self._change(
            now,
            state=IntentState.CANCELLED,
            lease_owner=None,
            lease_expires_at=None,
            close_reason=reason,
        )

    def steer(self, actor: str, text: str, now: datetime) -> Intent:
        if self.terminal:
            raise InvalidTransition("Cannot steer a terminal intent")
        note = SteeringNote(actor, text, now)
        return self._change(now, steering=(*self.steering, note))

    def _assert_lease(self, owner: str, now: datetime) -> None:
        require_utc(now, "now")
        if self.lease_owner != owner:
            raise InvalidTransition("Intent is leased by another worker")
        if self.lease_expires_at is None or self.lease_expires_at <= now:
            raise InvalidTransition("Intent lease has expired")

    def _require_state(self, *states: IntentState) -> None:
        if self.state not in states:
            expected = ", ".join(state.value for state in states)
            raise InvalidTransition(f"Intent {self.id} must be in {expected}; current state is {self.state}")

    def _transition(self, state: IntentState, now: datetime) -> Intent:
        return self._change(now, state=state, close_reason=None)

    def _change(self, now: datetime, **changes: object) -> Intent:
        require_utc(now, "now")
        if now < self.updated_at:
            raise InvariantViolation("Intent time cannot move backwards")
        return replace(self, **changes, version=self.version + 1, updated_at=now)  # type: ignore[arg-type]


@dataclass(frozen=True, slots=True)
class Observation:
    id: ObservationId
    engagement_id: EngagementId
    action_id: ActionId | None
    source: str
    observed_at: datetime
    evidence_ids: tuple[EvidenceId, ...]
    summary: str

    def __post_init__(self) -> None:
        require_text(self.source, "observation source")
        require_text(self.summary, "observation summary")
        require_utc(self.observed_at, "observation time")
        if self.action_id is None and not self.source.startswith(("import.", "operator.")):
            raise InvariantViolation("Only import and operator observations may omit an action")
        if len(set(self.evidence_ids)) != len(self.evidence_ids):
            raise InvariantViolation("Observation evidence must be unique")

    @classmethod
    def create(
        cls,
        engagement_id: EngagementId,
        action_id: ActionId | None,
        source: str,
        summary: str,
        evidence_ids: tuple[EvidenceId, ...] = (),
        *,
        observed_at: datetime | None = None,
    ) -> Observation:
        return cls(
            ObservationId(new_id()),
            engagement_id,
            action_id,
            source,
            observed_at or utc_now(),
            evidence_ids,
            summary,
        )
