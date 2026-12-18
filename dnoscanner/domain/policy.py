from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from enum import StrEnum
from typing import Self, cast

from pydantic.dataclasses import dataclass

from .common import Fingerprint, require_text, require_utc, utc_now
from .engagement import Origin, Scope, TcpTarget
from .errors import InvalidTransition, InvariantViolation
from .execution import ActionSpec
from .ids import ApprovalId, EngagementId, new_id


class DecisionKind(StrEnum):
    ALLOW = "allow"
    DENY = "deny"
    ASK = "ask"


@dataclass(frozen=True, slots=True)
class PolicyDecision:
    kind: DecisionKind
    action_hash: Fingerprint
    scope_version: int
    reason: str
    decided_at: datetime

    def __post_init__(self) -> None:
        if self.scope_version < 1:
            raise InvariantViolation("Policy scope version must be positive")
        require_text(self.reason, "policy reason")
        require_utc(self.decided_at, "policy decision time")


class PolicyEngine:
    def evaluate(
        self,
        action: ActionSpec,
        scope: Scope,
        now: datetime,
        *,
        origin: Origin | None = None,
        tcp_target: TcpTarget | None = None,
        requires_approval: bool = False,
    ) -> PolicyDecision:
        action_hash = action.fingerprint

        def decide(kind: DecisionKind, reason: str) -> PolicyDecision:
            return PolicyDecision(kind, action_hash, scope.version, reason, now)

        try:
            scope.assert_active(now)
        except InvariantViolation as exc:
            return decide(DecisionKind.DENY, str(exc))
        if origin is not None and not scope.allows_origin(origin, now):
            return decide(DecisionKind.DENY, f"Origin is outside scope: {origin.key}")
        if tcp_target is not None and not scope.allows_tcp(tcp_target, now):
            return decide(DecisionKind.DENY, f"TCP target is outside scope: {tcp_target.host}:{tcp_target.port}")
        if origin is None and tcp_target is None and action.kind.startswith(("http.", "tcp.", "network.")):
            return decide(DecisionKind.DENY, "Network action requires a typed target")
        if requires_approval or (action.side_effecting and not action.approval_exempt):
            return decide(DecisionKind.ASK, "Action requires operator approval")
        return decide(DecisionKind.ALLOW, "Action is inside scope and permitted by policy")


class ApprovalScope(StrEnum):
    ONCE = "once"
    SESSION = "session"
    RULE = "rule"


class ApprovalState(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    DENIED = "denied"
    EXPIRED = "expired"
    REVOKED = "revoked"
    CONSUMED = "consumed"


@dataclass(frozen=True, slots=True)
class ApprovalRequest:
    id: ApprovalId
    engagement_id: EngagementId
    action_hash: Fingerprint
    scope_version: int
    reason: str
    response_schema_json: str
    state: ApprovalState
    created_at: datetime
    expires_at: datetime
    version: int = 1
    decided_by: str | None = None
    decided_at: datetime | None = None
    approval_scope: ApprovalScope = ApprovalScope.ONCE

    def __post_init__(self) -> None:
        if self.scope_version < 1 or self.version < 1:
            raise InvariantViolation("Approval scope and aggregate versions must be positive")
        require_text(self.reason, "approval reason")
        require_text(self.response_schema_json, "approval response schema")
        require_utc(self.created_at, "approval creation time")
        require_utc(self.expires_at, "approval expiry")
        if self.expires_at <= self.created_at:
            raise InvariantViolation("Approval expiry must follow creation")
        if self.decided_at is not None:
            require_utc(self.decided_at, "approval decision time")
        if self.state in {ApprovalState.APPROVED, ApprovalState.DENIED} and self.decided_by is None:
            raise InvariantViolation("Approval decision requires an actor")

    @classmethod
    def create(
        cls,
        engagement_id: EngagementId,
        decision: PolicyDecision,
        expires_at: datetime,
        *,
        response_schema_json: str = "{}",
        approval_scope: ApprovalScope = ApprovalScope.ONCE,
        created_at: datetime | None = None,
    ) -> ApprovalRequest:
        if decision.kind != DecisionKind.ASK:
            raise InvariantViolation("Approval can be requested only for an ask decision")
        now = created_at or utc_now()
        return cls(
            ApprovalId(new_id()),
            engagement_id,
            decision.action_hash,
            decision.scope_version,
            decision.reason,
            response_schema_json,
            ApprovalState.PENDING,
            now,
            expires_at,
            approval_scope=approval_scope,
        )

    def approve(self, actor: str, now: datetime) -> ApprovalRequest:
        self._require_pending(now)
        require_text(actor, "approval actor")
        return self._change(
            state=ApprovalState.APPROVED,
            decided_by=actor,
            decided_at=now,
        )

    def deny(self, actor: str, now: datetime) -> ApprovalRequest:
        self._require_pending(now)
        require_text(actor, "approval actor")
        return self._change(
            state=ApprovalState.DENIED,
            decided_by=actor,
            decided_at=now,
        )

    def expire(self, now: datetime) -> ApprovalRequest:
        self._require_state(ApprovalState.PENDING)
        if now < self.expires_at:
            raise InvalidTransition("Approval cannot expire before its deadline")
        return self._change(state=ApprovalState.EXPIRED, decided_at=now)

    def revoke(self, actor: str, now: datetime) -> ApprovalRequest:
        self._require_state(ApprovalState.APPROVED, ApprovalState.PENDING)
        require_text(actor, "revocation actor")
        return self._change(state=ApprovalState.REVOKED, decided_by=actor, decided_at=now)

    def consume(self, action_hash: Fingerprint, scope_version: int, now: datetime) -> ApprovalRequest:
        self.assert_usable(action_hash, scope_version, now)
        if self.approval_scope != ApprovalScope.ONCE:
            raise InvalidTransition("Only a once approval is consumable")
        return self._change(state=ApprovalState.CONSUMED)

    def assert_usable(self, action_hash: Fingerprint, scope_version: int, now: datetime) -> None:
        require_utc(now, "now")
        if self.state != ApprovalState.APPROVED:
            raise InvalidTransition(f"Approval is not usable in state {self.state}")
        if now >= self.expires_at:
            raise InvalidTransition("Approval has expired")
        if self.action_hash != action_hash:
            raise InvalidTransition("Approval belongs to a different action")
        if self.scope_version != scope_version:
            raise InvalidTransition("Approval belongs to a different scope version")

    def _require_pending(self, now: datetime) -> None:
        self._require_state(ApprovalState.PENDING)
        require_utc(now, "now")
        if now >= self.expires_at:
            raise InvalidTransition("Approval has expired")

    def _require_state(self, *states: ApprovalState) -> None:
        if self.state not in states:
            raise InvalidTransition(f"Approval {self.id} must be in {states}; current state is {self.state}")

    def _change(self, **changes: object) -> ApprovalRequest:
        return cast(Self, replace(self, **changes, version=self.version + 1))  # type: ignore[arg-type]
