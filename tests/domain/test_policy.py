from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from dnoscanner.domain.engagement import Origin, Scope
from dnoscanner.domain.errors import InvalidTransition
from dnoscanner.domain.execution import ActionSpec
from dnoscanner.domain.ids import EngagementId
from dnoscanner.domain.policy import ApprovalRequest, ApprovalState, DecisionKind, PolicyEngine


def test_policy_is_scope_bound_and_side_effects_require_approval(scope: Scope, now: datetime) -> None:
    engine = PolicyEngine()
    allowed = engine.evaluate(ActionSpec.create("probe", "local", {}), scope, now)
    denied = engine.evaluate(
        ActionSpec.create("http.request", "https://other.example", {}),
        scope,
        now,
        origin=Origin.parse("https://other.example"),
    )
    asked = engine.evaluate(
        ActionSpec.create("http.request", "https://example.com", {}, side_effecting=True),
        scope,
        now,
        origin=Origin.parse("https://example.com"),
    )

    assert allowed.kind == DecisionKind.ALLOW
    assert denied.kind == DecisionKind.DENY
    assert asked.kind == DecisionKind.ASK


def test_expired_scope_is_denied(scope: Scope, now: datetime) -> None:
    decision = PolicyEngine().evaluate(
        ActionSpec.create("probe", "local", {}),
        replace(scope, expires_at=now),
        now,
    )

    assert decision.kind == DecisionKind.DENY
    assert "expired" in decision.reason


def test_approval_is_bound_to_action_scope_and_deadline(
    scope: Scope,
    now: datetime,
    engagement_id: EngagementId,
) -> None:
    action = ActionSpec.create("probe", "local", {}, side_effecting=True)
    decision = PolicyEngine().evaluate(action, scope, now)
    approval = ApprovalRequest.create(
        engagement_id,
        decision,
        now + timedelta(minutes=5),
        created_at=now,
    )

    with pytest.raises(InvalidTransition, match="expired"):
        approval.approve("operator", now + timedelta(minutes=5))

    approved = approval.approve("operator", now)
    with pytest.raises(InvalidTransition, match="different scope"):
        approved.assert_usable(action.fingerprint, scope.version + 1, now)
    with pytest.raises(InvalidTransition, match="different action"):
        approved.assert_usable(ActionSpec.create("other", "local", {}).fingerprint, scope.version, now)

    consumed = approved.consume(action.fingerprint, scope.version, now)
    assert consumed.state == ApprovalState.CONSUMED
    with pytest.raises(InvalidTransition, match="not usable"):
        consumed.assert_usable(action.fingerprint, scope.version, now)


def test_revoked_approval_cannot_execute(scope: Scope, now: datetime, engagement_id: EngagementId) -> None:
    action = ActionSpec.create("probe", "local", {}, side_effecting=True)
    decision = PolicyEngine().evaluate(action, scope, now)
    approval = ApprovalRequest.create(engagement_id, decision, now + timedelta(minutes=1), created_at=now)
    approval = approval.approve("operator", now).revoke("operator", now)

    assert approval.state == ApprovalState.REVOKED
    with pytest.raises(InvalidTransition, match="not usable"):
        approval.assert_usable(action.fingerprint, scope.version, now)


def test_approval_exemption_is_explicit_and_scope_is_still_enforced(scope: Scope, now: datetime) -> None:
    action = ActionSpec.create(
        "http.request",
        "https://example.com",
        {},
        side_effecting=True,
        approval_exempt=True,
    )

    allowed = PolicyEngine().evaluate(action, scope, now, origin=Origin.parse("https://example.com"))
    denied = PolicyEngine().evaluate(action, scope, now, origin=Origin.parse("https://other.example"))

    assert allowed.kind == DecisionKind.ALLOW
    assert denied.kind == DecisionKind.DENY
