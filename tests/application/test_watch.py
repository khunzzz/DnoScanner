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
