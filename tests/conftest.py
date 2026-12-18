from __future__ import annotations

import ipaddress
from datetime import UTC, datetime, timedelta

import pytest

from dnoscanner.domain.engagement import Origin, Scope
from dnoscanner.domain.ids import AssetId, EngagementId, EvidenceId, WorkspaceId, new_id


@pytest.fixture
def now() -> datetime:
    return datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


@pytest.fixture
def workspace_id() -> WorkspaceId:
    return WorkspaceId(new_id())


@pytest.fixture
def engagement_id() -> EngagementId:
    return EngagementId(new_id())


@pytest.fixture
def asset_id() -> AssetId:
    return AssetId(new_id())


@pytest.fixture
def evidence_id() -> EvidenceId:
    return EvidenceId(new_id())


@pytest.fixture
def scope(now: datetime) -> Scope:
    return Scope(
        version=1,
        authorization_confirmed=True,
        origins=(Origin.parse("https://example.com"),),
        tcp_targets=(),
        networks=(ipaddress.ip_network("192.0.2.0/24"),),
        expires_at=now + timedelta(days=1),
    )
