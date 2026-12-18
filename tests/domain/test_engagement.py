from __future__ import annotations

import ipaddress
from dataclasses import replace
from datetime import timedelta

import pytest

from dnoscanner.domain.engagement import Engagement, EngagementState, Goal, Origin, Scope
from dnoscanner.domain.errors import InvalidTransition, InvariantViolation
from dnoscanner.domain.ids import WorkspaceId


def test_origin_canonicalization() -> None:
    assert Origin.parse("HTTPS://Example.COM.").key == "https://example.com:443"
    assert Origin.parse("http://[2001:db8::1]").key == "http://[2001:db8::1]:80"


def test_engagement_happy_path(scope: Scope, now, workspace_id: WorkspaceId) -> None:
    engagement = Engagement.create(workspace_id, "shop", scope, created_at=now)
    engagement = engagement.with_goals((Goal.create("Check access", "Every role is covered"),), now)
    engagement = engagement.mark_ready(now)
    engagement = engagement.start(now)
    engagement = engagement.pause(now)
    engagement = engagement.resume(now)
    engagement = engagement.complete("Coverage complete", now)

    assert engagement.state == EngagementState.COMPLETED
    assert engagement.version == 7
    assert engagement.completion_reason == "Coverage complete"


def test_ready_requires_goals_and_valid_scope(scope: Scope, now, workspace_id: WorkspaceId) -> None:
    engagement = Engagement.create(workspace_id, "shop", scope, created_at=now)
    with pytest.raises(InvariantViolation, match="requires goals"):
        engagement.mark_ready(now)

    unauthorized = replace(scope, authorization_confirmed=False)
    engagement = engagement.with_goals((Goal.create("Goal", "Proof"),), now)
    engagement = replace(engagement, scope=unauthorized)
    with pytest.raises(InvariantViolation, match="authorization"):
        engagement.mark_ready(now)


def test_scope_expiry_and_revocation_are_fail_closed(scope: Scope, now) -> None:
    expired = replace(scope, expires_at=now)
    with pytest.raises(InvariantViolation, match="expired"):
        expired.assert_active(now)

    revoked = replace(scope, revoked_at=now)
    with pytest.raises(InvariantViolation, match="revoked"):
        revoked.assert_active(now)


def test_scope_checks_origin_and_resolved_address(scope: Scope, now) -> None:
    assert scope.allows_origin(Origin.parse("https://example.com"), now)
    assert not scope.allows_origin(Origin.parse("https://other.example"), now)
    assert scope.allows_address(ipaddress.ip_address("192.0.2.10"))
    assert not scope.allows_address(ipaddress.ip_address("198.51.100.10"))


def test_invalid_engagement_transition(scope: Scope, now, workspace_id: WorkspaceId) -> None:
    engagement = Engagement.create(workspace_id, "shop", scope, created_at=now)
    with pytest.raises(InvalidTransition):
        engagement.start(now)


def test_scope_replacement_requires_new_version(scope: Scope, now, workspace_id: WorkspaceId) -> None:
    engagement = Engagement.create(workspace_id, "shop", scope, created_at=now)
    with pytest.raises(InvariantViolation, match="increase"):
        engagement.replace_scope(scope, now)

    updated = engagement.replace_scope(replace(scope, version=2, expires_at=now + timedelta(days=2)), now)
    assert updated.scope.version == 2
