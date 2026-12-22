from __future__ import annotations

import asyncio
import json
from datetime import datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from click.testing import CliRunner

from dnoscanner.application.watch import WatchService
from dnoscanner.cli import cli
from dnoscanner.contracts.events import EventEnvelope
from dnoscanner.contracts.watch import WatchEvent
from dnoscanner.domain.engagement import Engagement, Goal, Scope
from dnoscanner.domain.ids import new_id
from dnoscanner.infrastructure.persistence.memory import InMemoryState, InMemoryUnitOfWork


@pytest.mark.asyncio
async def test_watch_poll_is_incremental_and_projects_traffic(
    scope: Scope,
    now: datetime,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = InMemoryState()
    engagement = (
        Engagement.create(new_id(), "shop", scope, created_at=now)
        .with_goals((Goal.create("Coverage", "Fresh evidence"),), now)
        .mark_ready(now)
        .start(now)
    )
    exchange_id = new_id()
    async with InMemoryUnitOfWork(state) as uow:
        await uow.engagements.add(engagement.workspace_id, engagement)
        await uow.events.append(
            engagement.workspace_id,
            EventEnvelope.create(
                event_type="traffic.recorded",
                schema_version=1,
                occurred_at=now,
                workspace_id=engagement.workspace_id,
                engagement_id=engagement.id,
                aggregate_type="traffic_exchange",
                aggregate_id=exchange_id,
                aggregate_version=1,
                actor="executor",
                correlation_id=uuid4(),
                payload={
                    "exchange_id": str(exchange_id),
                    "method": "GET",
                    "origin": "https://example.com:443",
                    "path": "/account",
                    "status_code": 200,
                    "role": "user_a",
                    "duration_ms": 12,
                },
            ),
        )
        await uow.commit()
    service = WatchService(lambda: InMemoryUnitOfWork(state))

    snapshot = await service.poll(engagement.workspace_id, engagement.id)

    assert snapshot.state.value == "running"
    assert snapshot.cursor == 1
    assert snapshot.events[0].summary == "GET /account 200 role=user_a"
    assert snapshot.events[0].details["status_code"] == 200
    assert snapshot.traffic[0].exchange_id == exchange_id
    assert snapshot.active_intents == 0
    assert snapshot.coverage_gaps == 0

    repeated = await service.poll(engagement.workspace_id, engagement.id, after=snapshot.cursor)
    assert repeated.events == ()
    assert repeated.traffic == ()
    assert repeated.cursor == snapshot.cursor

    monkeypatch.setattr("dnoscanner.cli_commands.execution._container", lambda state: SimpleNamespace(watch=service))
    result = await asyncio.to_thread(
        lambda: CliRunner().invoke(
            cli,
            [
                "--workspace",
                str(engagement.workspace_id),
                "--engagement",
                str(engagement.id),
                "run",
                "watch",
                "--once",
            ],
        )
    )
    assert result.exit_code == 0, result.output
    output = json.loads(result.output)
    assert output["engagement_name"] == "shop"
    assert output["traffic"][0]["path"] == "/account"

    logs = await asyncio.to_thread(
        lambda: CliRunner().invoke(
            cli,
            [
                "--workspace",
                str(engagement.workspace_id),
                "--engagement",
                str(engagement.id),
                "run",
                "logs",
                "--once",
            ],
        )
    )
    assert logs.exit_code == 0, logs.output
    assert "TRAFFIC" in logs.output
    assert "GET /account 200 role=user_a" in logs.output

    from dnoscanner.cli_commands.execution import _format_watch_event

    event = WatchEvent(
        sequence=2,
        event_id=uuid4(),
        event_type="planning.round_completed",
        occurred_at=now,
        actor="planner",
        summary="completion=in_progress accepted=1 duplicates=0",
        details={
            "completion": "in_progress",
            "model_id": "test-model",
            "accepted_intents": 1,
            "proposal_hypotheses": 2,
            "proposal_intents": 1,
            "input_tokens": 100,
            "output_tokens": 20,
            "reason": "Testing a new hypothesis",
        },
    )
    rendered = _format_watch_event(event)
    assert "PLAN in_progress" in rendered
    assert "Testing a new hypothesis" in rendered
    assert "Tokens: input=100 output=20" in rendered
    assert str(event.event_id) not in rendered
    assert event.summary not in rendered

    action_id = uuid4()
    approval = WatchEvent(
        sequence=3,
        event_id=uuid4(),
        event_type="action.approval_requested",
        occurred_at=now,
        actor="planner",
        summary="execution must not be shown",
        details={
            "action_id": str(action_id),
            "action_kind": "http.request",
            "target": "https://example.com",
            "state": "intended",
        },
    )
    rendered = _format_watch_event(approval)
    assert "WAIT http.request approval required" in rendered
    assert "Target: https://example.com" in rendered
    assert str(action_id) not in rendered
    assert approval.summary not in rendered


@pytest.mark.asyncio
async def test_run_logs_formats_rich_events_and_ndjson(
    now: datetime,
    scope: Scope,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = InMemoryState()
    workspace_id = new_id()
    engagement = Engagement.create(workspace_id, "shop", scope, created_at=now)

    payloads = [
        (
            "action.succeeded",
            {
                "state": "succeeded",
                "action_kind": "http.request",
                "target": "https://example.com/account?token=secrettoken123",
                "requests": 1,
            },
        ),
        (
            "intent.completed",
            {
                "state": "failed",
                "reason": "upstream timeout",
                "action_kind": "http.request",
                "target": "https://example.com/pay",
            },
        ),
        (
            "brief.failed",
            {
                "failure_kind": "unavailable",
                "reason": "HTTP 401: invalid credentials",
                "model_id": "m",
                "duration_ms": 15,
            },
        ),
    ]
    async with InMemoryUnitOfWork(state) as uow:
        await uow.engagements.add(workspace_id, engagement)
        for event_type, payload in payloads:
            await uow.events.append(
                workspace_id,
                EventEnvelope.create(
                    event_type=event_type,
                    schema_version=1,
                    occurred_at=now,
                    workspace_id=workspace_id,
                    engagement_id=engagement.id,
                    aggregate_type="test",
                    aggregate_id=new_id(),
                    aggregate_version=1,
                    actor="test",
                    correlation_id=uuid4(),
                    payload=payload,
                ),
            )
        await uow.commit()

    monkeypatch.setattr(
        "dnoscanner.cli_commands.execution._container",
        lambda state: SimpleNamespace(watch=WatchService(lambda: InMemoryUnitOfWork(state))),
    )
    service = WatchService(lambda: InMemoryUnitOfWork(state))
    monkeypatch.setattr("dnoscanner.cli_commands.execution._container", lambda _state: SimpleNamespace(watch=service))

    base = ["--workspace", str(workspace_id), "--engagement", str(engagement.id)]
    text = await asyncio.to_thread(lambda: CliRunner().invoke(cli, [*base, "run", "logs", "--once"]))
    assert text.exit_code == 0, text.output
    assert "DONE http.request succeeded" in text.output
    assert "ERROR intent failed" in text.output
    assert "upstream timeout" in text.output
    assert "ERROR ANALYSIS failed (unavailable)" in text.output
    assert "HTTP 401: invalid credentials" in text.output
    assert "secrettoken123" not in text.output

    as_json = await asyncio.to_thread(lambda: CliRunner().invoke(cli, ["--json", *base, "run", "logs", "--once"]))
    assert as_json.exit_code == 0, as_json.output
    lines = [json.loads(line) for line in as_json.output.strip().splitlines()]
    assert [item["event_type"] for item in lines] == ["action.succeeded", "intent.completed", "brief.failed"]
    assert lines[0]["details"]["action_kind"] == "http.request"
    assert lines[1]["details"]["reason"] == "upstream timeout"
    assert "secrettoken123" not in as_json.output

    from dnoscanner.cli_commands.execution import _format_watch_event

    unknown = WatchEvent(
        sequence=9,
        event_id=uuid4(),
        event_type="action.unknown_outcome",
        occurred_at=now,
        actor="executor",
        summary="hidden",
        details={"action_kind": "sandbox.exec", "target": "https://example.com", "reason": "timeout"},
    )
    rendered = _format_watch_event(unknown)
    assert "unknown outcome; reconciliation required" in rendered
    assert "Do not retry blindly" in rendered
