from __future__ import annotations

import base64
import json
from datetime import datetime
from pathlib import Path

import pytest

from dnoscanner.application.evidence import EvidenceService
from dnoscanner.application.observations import ObservationService
from dnoscanner.application.reporting import ReportingService
from dnoscanner.application.traffic import TrafficService
from dnoscanner.contracts.traffic import ReplayMode, TrafficExchange
from dnoscanner.domain.engagement import Engagement, Goal, Scope
from dnoscanner.domain.evidence import EvidenceRole
from dnoscanner.domain.ids import RequestTemplateId, TrafficExchangeId, new_id
from dnoscanner.infrastructure.artifacts.local import LocalArtifactStore
from dnoscanner.infrastructure.persistence.memory import InMemoryState, InMemoryUnitOfWork


class FixedClock:
    def __init__(self, now: datetime) -> None:
        self.value = now

    def now(self) -> datetime:
        return self.value


@pytest.mark.asyncio
async def test_har_export_uses_immutable_http_evidence(scope: Scope, now: datetime, tmp_path: Path) -> None:
    state = InMemoryState()
    engagement = (
        Engagement.create(new_id(), "shop", scope, created_at=now)
        .with_goals((Goal.create("export", "HAR"),), now)
        .mark_ready(now)
        .start(now)
    )
    async with InMemoryUnitOfWork(state) as uow:
        await uow.engagements.add(engagement.workspace_id, engagement)
        await uow.commit()
    clock = FixedClock(now)
    artifacts = LocalArtifactStore(tmp_path)
    evidence_service = EvidenceService(lambda: InMemoryUnitOfWork(state), artifacts, clock)
    request = await evidence_service.capture(
        engagement.workspace_id,
        engagement.id,
        b"GET /private?account=1 HTTP/1.1\r\nHost: example.com\r\n\r\n",
        "application/http-request",
        "proof",
        EvidenceRole.PROOF,
        "http.replay",
        source_action_id=None,
        asset_ids=(),
        scope_version=1,
        target_build="build-1",
        session_version="1",
        actor="executor",
        correlation_id=new_id(),
    )
    response = await evidence_service.capture(
        engagement.workspace_id,
        engagement.id,
        b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\n\r\nprivate",
        "application/http-response",
        "proof",
        EvidenceRole.PROOF,
        "http.replay",
        source_action_id=None,
        asset_ids=(),
        scope_version=1,
        target_build="build-1",
        session_version="1",
        actor="executor",
        correlation_id=new_id(),
    )
    exchange = TrafficExchange(
        id=TrafficExchangeId(new_id()),
        engagement_id=engagement.id,
        action_id=None,
        request_template_id=RequestTemplateId(new_id()),
        origin=scope.origins[0],
        method="GET",
        path="/private",
        query_hash=None,
        role="user_a",
        session_id=None,
        session_version="1",
        scope_version=1,
        replay_mode=ReplayMode.PROOF,
        status_code=200,
        duration_ms=12,
        evidence_ids=(request.id, response.id),
        recorded_at=now,
    )
    traffic = TrafficService(
        lambda: InMemoryUnitOfWork(state), ObservationService(lambda: InMemoryUnitOfWork(state), clock), clock
    )
    await traffic.record(engagement.workspace_id, exchange, actor="executor", correlation_id=new_id())

    exported = await ReportingService(lambda: InMemoryUnitOfWork(state), artifacts, clock).export(
        engagement.workspace_id, engagement.id, ("har",)
    )

    entry = json.loads(exported["har"])["log"]["entries"][0]
    assert entry["request"]["method"] == "GET"
    assert entry["request"]["url"] == "https://example.com:443/private?account=1"
    assert entry["request"]["queryString"] == [{"name": "account", "value": "1"}]
    assert entry["response"]["status"] == 200
    assert base64.b64decode(entry["response"]["content"]["text"]) == b"private"
