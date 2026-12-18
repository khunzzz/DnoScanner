from __future__ import annotations

import json
import socket
from datetime import datetime
from pathlib import Path
from uuid import uuid4

import pytest

from dnoscanner.composition import in_memory_web
from dnoscanner.contracts.traffic import ReplayMode
from dnoscanner.domain.budget import Usage
from dnoscanner.domain.coverage import CoverageState
from dnoscanner.domain.engagement import Goal, Scope
from dnoscanner.domain.graphs import GraphKind
from dnoscanner.domain.ledger import ExecutionState
from dnoscanner.infrastructure.persistence.memory import InMemoryUnitOfWork
from dnoscanner.ports.execution import ExecutorOutcome
from dnoscanner.ports.http import HttpRequestData, HttpResponseData


class FixedClock:
    def __init__(self, now: datetime) -> None:
        self.value = now

    def now(self) -> datetime:
        return self.value


class FakeTransport:
    def __init__(self) -> None:
        self.requests: list[HttpRequestData] = []

    async def send(
        self,
        request: HttpRequestData,
        endpoint,
        *,
        timeout_seconds: float,
        max_response_bytes: int,
    ) -> HttpResponseData:
        self.requests.append(request)
        return HttpResponseData(
            status_code=200,
            reason="OK",
            http_version="HTTP/1.1",
            headers=(("X-Target-Build", "build-1"),),
            body=b"fresh hidden response",
            duration_ms=1,
        )


@pytest.mark.asyncio
async def test_web_surface_extracts_redacts_and_replays_hidden_endpoint(
    scope: Scope,
    now: datetime,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args: [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("192.0.2.10", 443))],
    )
    transport = FakeTransport()
    core = in_memory_web(tmp_path / "artifacts", FixedClock(now), transport=transport)
    workspace = await core.engagements.create_workspace("client", actor="operator", correlation_id=uuid4())
    engagement = await core.engagements.create_engagement(
        workspace.id,
        "shop",
        scope,
        (Goal.create("Web surface", "Fresh hidden endpoint evidence"),),
        actor="operator",
        correlation_id=uuid4(),
    )
    engagement = await core.engagements.mark_ready(
        workspace.id, engagement.id, engagement.version, actor="operator", correlation_id=uuid4()
    )
    engagement = await core.engagements.start(
        workspace.id, engagement.id, engagement.version, actor="operator", correlation_id=uuid4()
    )
    budget = await core.actions.create_budget(
        workspace.id, engagement.id, Usage(requests=10), actor="operator", correlation_id=uuid4()
    )
    assert core.web_surface is not None and core.replay is not None
    secret = "javascript-secret-value"
    javascript = f'''
        const apiToken = "{secret}";
        fetch("/internal/hidden");
        axios.post("/coupons");
        fetch("https://third.example/outside");
    '''.encode()
    source_map = json.dumps(
        {
            "version": 3,
            "sources": ["src/original.ts"],
            "sourcesContent": ["fetch('/from-source-map')"],
            "names": [],
            "mappings": "AAAA",
        }
    ).encode()

    result = await core.web_surface.analyze(
        workspace.id,
        engagement.id,
        javascript,
        source_url="https://example.com/static/app.js",
        role="anonymous",
        source_map=source_map,
        actor="operator",
        correlation_id=uuid4(),
    )
    duplicate = await core.web_surface.analyze(
        workspace.id,
        engagement.id,
        javascript,
        source_url="https://example.com/static/app.js",
        role="anonymous",
        source_map=source_map,
        actor="operator",
        correlation_id=uuid4(),
    )

    assert duplicate.duplicate
    assert result.operation_count == 4
    assert len(result.request_template_ids) == 3
    assert result.out_of_scope_count == 1
    assert len(result.reconstructed_sources) == 1
    templates = await core.replay.templates(workspace.id, engagement.id)
    hidden = next(item for item in templates if item.path == "/internal/hidden")
    assert all(template.origin.host == "example.com" for template in templates)

    async with InMemoryUnitOfWork(core.state) as uow:
        report = await uow.evidence.get(workspace.id, result.report_evidence_id)
        assert report is not None
        report_bytes = await core.artifacts.get(report.artifact)
        assert secret.encode() not in report_bytes
        graph = await uow.graphs.get(workspace.id, engagement.id, GraphKind.ASSET)
        assert graph is not None
        assert any(node.kind == "javascript_version" for node in graph.nodes)
        assert len(await uow.web_imports.list(workspace.id, engagement.id)) == 1
        assert len(await uow.observations.list(workspace.id, engagement.id)) == 1
        assert all(secret.encode() not in event.to_canonical_bytes() for event in core.state.events)
        await uow.commit()

    submission = await core.replay.create(
        workspace.id,
        engagement.id,
        hidden.id,
        budget.id,
        role="anonymous",
        replay_mode=ReplayMode.PROOF,
        idempotency_key="js-hidden-replay",
    )
    prepared = await core.actions.prepare(
        workspace.id,
        engagement.id,
        submission.input.action,
        origin=hidden.origin,
        actor="operator",
        correlation_id=uuid4(),
    )
    dispatch = await core.actions.mark_dispatched(
        workspace.id,
        engagement.id,
        prepared.execution.id,
        prepared.execution.version,
        budget.id,
        budget.version,
        submission.input.estimate,
        "test-worker",
        origin=hidden.origin,
        actor="operator",
        correlation_id=uuid4(),
    )
    executed = await core.core_activities.execute_action(submission.input, 1)
    assert executed.outcome == ExecutorOutcome.SUCCEEDED, executed.reason
    completed = await core.core_activities.complete_action(submission.input, dispatch, executed)
    assert completed.state == ExecutionState.SUCCEEDED
    assert len(transport.requests) == 1
    assert transport.requests[0].url == "https://example.com/internal/hidden"

    async with InMemoryUnitOfWork(core.state) as uow:
        coverage = await uow.coverage.list(workspace.id, engagement.id)
        hidden_coverage = next(item for item in coverage if item.cell.endpoint == "/internal/hidden")
        assert hidden_coverage.state == CoverageState.COVERED
        assert hidden_coverage.evidence_ids
        await uow.commit()
