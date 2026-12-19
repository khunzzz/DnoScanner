from __future__ import annotations

import base64
import ipaddress
import json
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pytest
from websockets.asyncio.server import ServerConnection, serve

from dnoscanner.application.actions import ActionService, PolicyDenied
from dnoscanner.application.evidence import EvidenceService
from dnoscanner.application.observations import ObservationService
from dnoscanner.application.replay import ReplayService
from dnoscanner.application.sessions import SessionBroker
from dnoscanner.application.traffic import TrafficService
from dnoscanner.contracts.protocols import ProtocolKind
from dnoscanner.contracts.traffic import ReplayMode, RequestTemplate
from dnoscanner.domain.budget import Usage
from dnoscanner.domain.engagement import Engagement, Goal, Origin, Scope
from dnoscanner.domain.ids import EvidenceId, RequestTemplateId, new_id
from dnoscanner.infrastructure.artifacts.local import LocalArtifactStore
from dnoscanner.infrastructure.http.executor import HttpReplayExecutor
from dnoscanner.infrastructure.http.transport import HttpxTransport
from dnoscanner.infrastructure.persistence.memory import InMemoryState, InMemoryUnitOfWork
from dnoscanner.infrastructure.protocols.executor import ProtocolReplayExecutor
from dnoscanner.infrastructure.protocols.websocket import WebSocketProtocolAdapter
from dnoscanner.infrastructure.rate_limits.memory import InMemoryRequestGate
from dnoscanner.infrastructure.secrets.memory import InMemorySecretVault
from dnoscanner.infrastructure.sessions.static import StaticSessionStrategy
from dnoscanner.ports.execution import ExecutionContext, ExecutorOutcome


class FixedClock:
    def __init__(self, now: datetime) -> None:
        self.value = now

    def now(self) -> datetime:
        return self.value


@pytest.mark.asyncio
async def test_protocol_submission_executes_once_with_evidence_observation_and_traffic(
    now: datetime, tmp_path: Path
) -> None:
    connections = 0

    async def handler(socket: ServerConnection) -> None:
        nonlocal connections
        connections += 1
        await socket.send("fresh-message")

    async with serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        origin = Origin.parse(f"http://127.0.0.1:{port}")
        scope = Scope(
            version=1,
            authorization_confirmed=True,
            origins=(origin,),
            tcp_targets=(),
            networks=(ipaddress.ip_network("127.0.0.0/8"),),
        )
        state = InMemoryState()
        workspace_id = new_id()
        engagement = (
            Engagement.create(workspace_id, "lab", scope, created_at=now)
            .with_goals((Goal.create("protocol", "fresh evidence"),), now)
            .mark_ready(now)
            .start(now)
        )
        template = RequestTemplate(
            id=RequestTemplateId(new_id()),
            engagement_id=engagement.id,
            origin=origin,
            method="GET",
            path="/socket",
            source_evidence_id=EvidenceId(new_id()),
            source_role="anonymous",
            created_at=now,
        )
        async with InMemoryUnitOfWork(state) as uow:
            await uow.engagements.add(workspace_id, engagement)
            await uow.request_templates.add(workspace_id, template)
            await uow.commit()

        def factory() -> InMemoryUnitOfWork:
            return InMemoryUnitOfWork(state)

        clock = FixedClock(now)
        actions = ActionService(factory, clock)
        budget = await actions.create_budget(
            workspace_id,
            engagement.id,
            Usage(actions=5, requests=5),
            actor="operator",
            correlation_id=new_id(),
        )
        submission = await ReplayService(factory, clock).create(
            workspace_id,
            engagement.id,
            template.id,
            budget.id,
            role="anonymous",
            replay_mode=ReplayMode.PROOF,
            protocol=ProtocolKind.WEBSOCKET,
        )
        assert submission.input.action.spec.kind == "protocol.websocket"

        vault = InMemorySecretVault()
        artifacts = LocalArtifactStore(tmp_path / "artifacts")
        replay = HttpReplayExecutor(
            factory,
            vault,
            SessionBroker(factory, vault, (StaticSessionStrategy(),), clock),
            InMemoryRequestGate(),
            HttpxTransport(),
            artifacts,
            EvidenceService(factory, artifacts, clock),
            ObservationService(factory, clock),
            TrafficService(factory, ObservationService(factory, clock), clock),
            clock,
        )
        executor = ProtocolReplayExecutor(replay, (WebSocketProtocolAdapter(),))
        context = ExecutionContext(workspace_id=workspace_id, correlation_id=new_id(), scope=scope)

        result = await executor.execute(submission.input.action, 1, context)
        repeated = await executor.execute(submission.input.action, 1, context)

        assert result.outcome == ExecutorOutcome.SUCCEEDED, result.reason
        assert repeated.observation_id == result.observation_id
        assert connections == 1
        async with InMemoryUnitOfWork(state) as uow:
            exchanges = await uow.traffic.list(workspace_id, engagement.id)
            observations = await uow.observations.list(workspace_id, engagement.id)
            assert len(exchanges) == 1 and exchanges[0].status_code == 101
            assert len(observations) == 1 and observations[0].action_id == submission.input.action.id
            response = await uow.evidence.get(workspace_id, exchanges[0].evidence_ids[1])
            assert response is not None
            payload = json.loads(await artifacts.get(response.artifact))
            assert base64.b64decode(payload["messages"][0]["data_base64"]) == b"fresh-message"
            await uow.commit()


@pytest.mark.asyncio
async def test_protocol_executor_rejects_scope_drift_before_network(now: datetime, tmp_path: Path) -> None:
    origin = Origin.parse("http://127.0.0.1:8080")
    allowed = Scope(1, True, (origin,), (), (ipaddress.ip_network("127.0.0.0/8"),))
    drifted = replace(allowed, origins=(Origin.parse("https://outside.example"),))
    state = InMemoryState()
    workspace_id = new_id()
    engagement = (
        Engagement.create(workspace_id, "lab", allowed, created_at=now)
        .with_goals((Goal.create("protocol", "fresh evidence"),), now)
        .mark_ready(now)
        .start(now)
    )
    template = RequestTemplate(
        id=RequestTemplateId(new_id()),
        engagement_id=engagement.id,
        origin=origin,
        method="GET",
        path="/socket",
        source_evidence_id=EvidenceId(new_id()),
        source_role="anonymous",
        created_at=now,
    )
    async with InMemoryUnitOfWork(state) as uow:
        await uow.engagements.add(workspace_id, engagement)
        await uow.request_templates.add(workspace_id, template)
        await uow.commit()

    def factory() -> InMemoryUnitOfWork:
        return InMemoryUnitOfWork(state)

    clock = FixedClock(now)
    vault = InMemorySecretVault()
    artifacts = LocalArtifactStore(tmp_path / "artifacts")
    replay = HttpReplayExecutor(
        factory,
        vault,
        SessionBroker(factory, vault, (StaticSessionStrategy(),), clock),
        InMemoryRequestGate(),
        HttpxTransport(),
        artifacts,
        EvidenceService(factory, artifacts, clock),
        ObservationService(factory, clock),
        TrafficService(factory, ObservationService(factory, clock), clock),
        clock,
    )
    executor = ProtocolReplayExecutor(replay, (WebSocketProtocolAdapter(),))
    budget = Usage(actions=5, requests=5)
    actions = ActionService(factory, clock)
    account = await actions.create_budget(
        workspace_id, engagement.id, budget, actor="operator", correlation_id=new_id()
    )
    submission = await ReplayService(factory, clock).create(
        workspace_id,
        engagement.id,
        template.id,
        account.id,
        role="anonymous",
        replay_mode=ReplayMode.PROOF,
        protocol=ProtocolKind.WEBSOCKET,
    )
    with pytest.raises(PolicyDenied):
        await actions.prepare(
            workspace_id,
            engagement.id,
            submission.input.action,
            origin=Origin.parse("https://outside.example"),
            actor="operator",
            correlation_id=new_id(),
        )
    result = await executor.execute(
        submission.input.action,
        1,
        ExecutionContext(workspace_id=workspace_id, correlation_id=new_id(), scope=drifted),
    )

    assert result.outcome == ExecutorOutcome.FAILED
    assert result.reason == "Protocol replay failed: ExecutionScopeError"
    assert state.records["traffic_exchange"] == {}
