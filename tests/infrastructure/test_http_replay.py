from __future__ import annotations

import ipaddress
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

import pytest

from dnoscanner.application.evidence import EvidenceService
from dnoscanner.application.observations import ObservationService
from dnoscanner.application.sessions import SessionBroker
from dnoscanner.application.traffic import TrafficService
from dnoscanner.contracts.traffic import HeaderSpec, RequestTemplate, ValueSpec
from dnoscanner.domain.coverage import CoverageState
from dnoscanner.domain.engagement import Engagement, Goal, Origin, Scope
from dnoscanner.domain.evidence import EvidenceRole
from dnoscanner.domain.execution import Action, ActionSpec
from dnoscanner.domain.ids import (
    EvidenceId,
    IntentId,
    RequestTemplateId,
    WorkspaceId,
    new_id,
)
from dnoscanner.domain.session import Session
from dnoscanner.infrastructure.artifacts.local import LocalArtifactStore
from dnoscanner.infrastructure.http.executor import HttpReplayExecutor
from dnoscanner.infrastructure.http.transport import HttpxTransport
from dnoscanner.infrastructure.persistence.memory import InMemoryState, InMemoryUnitOfWork
from dnoscanner.infrastructure.rate_limits.memory import InMemoryRequestGate
from dnoscanner.infrastructure.secrets.memory import InMemorySecretVault
from dnoscanner.infrastructure.sessions.static import StaticSessionStrategy
from dnoscanner.ports.execution import ExecutionContext, ExecutorOutcome
from dnoscanner.ports.http import HttpRequestData, HttpResponseData


class FixedClock:
    def __init__(self, now: datetime) -> None:
        self.value = now

    def now(self) -> datetime:
        return self.value


class Handler(BaseHTTPRequestHandler):
    calls = 0
    authorization = ""

    def do_GET(self) -> None:
        type(self).calls += 1
        type(self).authorization = self.headers.get("Authorization", "")
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, format: str, *args: object) -> None:
        return


@pytest.fixture
def http_server():
    Handler.calls = 0
    Handler.authorization = ""
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


async def make_executor(now: datetime, tmp_path: Path, port: int):
    origin = Origin.parse(f"http://127.0.0.1:{port}")
    scope = Scope(
        version=1,
        authorization_confirmed=True,
        origins=(origin,),
        tcp_targets=(),
        networks=(ipaddress.ip_network("127.0.0.0/8"),),
    )
    state = InMemoryState()
    workspace_id = WorkspaceId(new_id())
    engagement = (
        Engagement.create(workspace_id, "lab", scope, created_at=now)
        .with_goals((Goal.create("goal", "proof"),), now)
        .mark_ready(now)
        .start(now)
    )
    vault = InMemorySecretVault()
    reference = await vault.create(engagement.id, b"raw-http-secret")
    evidence_id = EvidenceId(new_id())
    template = RequestTemplate(
        id=RequestTemplateId(new_id()),
        engagement_id=engagement.id,
        origin=origin,
        method="GET",
        path="/private",
        headers=(HeaderSpec(name="Authorization", value=ValueSpec(secret_ref=reference)),),
        source_evidence_id=evidence_id,
        source_role="user_a",
        created_at=now,
    )
    session = Session.create(engagement.id, "user_a", origin, (reference,), created_at=now)
    async with InMemoryUnitOfWork(state) as uow:
        await uow.engagements.add(workspace_id, engagement)
        await uow.request_templates.add(workspace_id, template)
        await uow.sessions.add(workspace_id, session)
        await uow.commit()

    def factory() -> InMemoryUnitOfWork:
        return InMemoryUnitOfWork(state)

    artifacts = LocalArtifactStore(tmp_path / "artifacts")
    evidence = EvidenceService(factory, artifacts, FixedClock(now))
    observations = ObservationService(factory, FixedClock(now))
    sessions = SessionBroker(factory, vault, (StaticSessionStrategy(),), FixedClock(now))
    executor = HttpReplayExecutor(
        factory,
        vault,
        sessions,
        InMemoryRequestGate(),
        HttpxTransport(),
        artifacts,
        evidence,
        observations,
        TrafficService(factory, observations, FixedClock(now)),
        FixedClock(now),
    )
    action = Action.create(
        engagement.id,
        IntentId(new_id()),
        ActionSpec.create(
            "http.request",
            origin.key,
            {
                "template_id": str(template.id),
                "role": "user_a",
                "replay_mode": "proof",
                "noise_profile": "normal",
            },
        ),
        created_at=now,
    )
    context = ExecutionContext(workspace_id=workspace_id, correlation_id=uuid4(), scope=scope)
    return state, executor, action, context, artifacts, template


@pytest.mark.asyncio
async def test_http_replay_captures_fresh_evidence_and_is_idempotent(
    now: datetime, tmp_path: Path, http_server
) -> None:
    state, executor, action, context, artifacts, _template = await make_executor(now, tmp_path, http_server.server_port)

    result = await executor.execute(action, 1, context)
    repeated = await executor.execute(action, 1, context)

    assert result.outcome == ExecutorOutcome.SUCCEEDED, result.reason
    assert repeated.observation_id == result.observation_id
    assert Handler.calls == 1
    assert Handler.authorization == "Bearer raw-http-secret" or Handler.authorization == "raw-http-secret"
    async with InMemoryUnitOfWork(state) as uow:
        exchanges = await uow.traffic.list(context.workspace_id, action.engagement_id)
        assert len(exchanges) == 1 and exchanges[0].status_code == 200
        connection = exchanges[0].connection
        assert connection is not None
        assert connection.kind.value == "direct"
        assert connection.resolved.host == "127.0.0.1"
        assert connection.connected.host == "127.0.0.1"
        coverage = await uow.coverage.list(context.workspace_id, action.engagement_id)
        assert len(coverage) == 1 and coverage[0].state == CoverageState.COVERED
        request_evidence = await uow.evidence.get(context.workspace_id, exchanges[0].evidence_ids[0])
        assert request_evidence is not None and request_evidence.role == EvidenceRole.PROOF
        raw = await artifacts.get(request_evidence.artifact)
        assert b"raw-http-secret" in raw
        assert all(b"raw-http-secret" not in event.to_canonical_bytes() for event in state.events)
        await uow.commit()


class FailingTransport:
    async def send(self, request: HttpRequestData, endpoint, *, timeout_seconds: float, max_response_bytes: int):
        raise ConnectionError("connection lost")


@pytest.mark.asyncio
async def test_side_effect_transport_failure_is_unknown(now: datetime, tmp_path: Path, http_server) -> None:
    _state, executor, action, context, _, _ = await make_executor(now, tmp_path, http_server.server_port)
    executor._transport = FailingTransport()
    side_effecting = Action.create(
        action.engagement_id,
        action.intent_id,
        ActionSpec.create("http.request", action.spec.target, action.spec.parameters, side_effecting=True),
        created_at=now,
    )

    result = await executor.execute(side_effecting, 1, context)
    assert result.outcome == ExecutorOutcome.UNKNOWN


class RedirectTransport:
    def __init__(self) -> None:
        self.calls = 0

    async def send(self, request: HttpRequestData, endpoint, *, timeout_seconds: float, max_response_bytes: int):
        self.calls += 1
        return HttpResponseData(
            status_code=302,
            reason="Found",
            http_version="HTTP/1.1",
            headers=(("Location", "https://other.example/landing?token=hidden"),),
            body=b"",
            duration_ms=1,
        )


@pytest.mark.asyncio
async def test_redirect_is_recorded_without_following_out_of_scope(now: datetime, tmp_path: Path, http_server) -> None:
    state, executor, action, context, _, _ = await make_executor(now, tmp_path, http_server.server_port)
    transport = RedirectTransport()
    executor._transport = transport

    result = await executor.execute(action, 1, context)

    assert result.outcome == ExecutorOutcome.SUCCEEDED, result.reason
    assert transport.calls == 1
    async with InMemoryUnitOfWork(state) as uow:
        exchanges = await uow.traffic.list(context.workspace_id, action.engagement_id)
        assert exchanges[0].redirect_in_scope is False
        assert exchanges[0].redirect_origin == Origin.parse("https://other.example")
        assert all(b"hidden" not in event.to_canonical_bytes() for event in state.events)
        await uow.commit()


@pytest.mark.asyncio
async def test_transport_pins_hostname_to_validated_address(http_server) -> None:
    from dnoscanner.ports.execution import ResolvedEndpoint

    response = await HttpxTransport().send(
        HttpRequestData(method="GET", url=f"http://localhost:{http_server.server_port}/"),
        ResolvedEndpoint(ip="127.0.0.1", port=http_server.server_port, family=2),
        timeout_seconds=2,
        max_response_bytes=1024,
    )

    assert response.status_code == 200
