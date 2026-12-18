from __future__ import annotations

from datetime import datetime
from pathlib import Path
from uuid import uuid4

import pytest

from dnoscanner.composition import in_memory_web
from dnoscanner.contracts.browser import BrowserCapture, BrowserCaptureRequest, BrowserLogEntry
from dnoscanner.domain.budget import Usage
from dnoscanner.domain.coverage import CoverageState
from dnoscanner.domain.engagement import Goal, Origin, Scope
from dnoscanner.domain.ledger import ExecutionState
from dnoscanner.infrastructure.persistence.memory import InMemoryUnitOfWork
from dnoscanner.ports.execution import ExecutorOutcome
from dnoscanner.ports.http import HttpResponseData


class FixedClock:
    def __init__(self, now: datetime) -> None:
        self.value = now

    def now(self) -> datetime:
        return self.value


class FakeTransport:
    async def send(self, request, endpoint, *, timeout_seconds: float, max_response_bytes: int) -> HttpResponseData:
        raise AssertionError("HTTP transport is not expected")


class FakeBrowserEngine:
    def __init__(self, secret: str) -> None:
        self.secret = secret
        self.requests: list[BrowserCaptureRequest] = []

    async def capture(self, request: BrowserCaptureRequest) -> BrowserCapture:
        self.requests.append(request)
        return BrowserCapture(
            screenshot=b"\x89PNG\r\n\x1a\nimage",
            dom=f"<html><body>{self.secret}</body></html>".encode(),
            console=(BrowserLogEntry(type="log", text=self.secret, location_url=request.url),),
            page_errors=("synthetic page error",),
            trace=b"PK\x03\x04trace",
            final_url="https://example.com/account?token=url-secret",
            title=f"Account {self.secret}",
            status_code=200,
            request_count=3,
            target_build="build-1",
        )


@pytest.mark.asyncio
async def test_browser_capture_evidence_redaction_and_idempotency(
    scope: Scope,
    now: datetime,
    tmp_path: Path,
) -> None:
    secret = "browser-raw-secret"
    engine = FakeBrowserEngine(secret)
    core = in_memory_web(
        tmp_path / "artifacts",
        FixedClock(now),
        transport=FakeTransport(),
        browser_engine=engine,
    )
    workspace = await core.engagements.create_workspace("client", actor="operator", correlation_id=uuid4())
    engagement = await core.engagements.create_engagement(
        workspace.id,
        "shop",
        scope,
        (Goal.create("Browser evidence", "Capture account page"),),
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
    assert core.storage_states is not None and core.browser is not None
    await core.storage_states.import_bytes(
        workspace.id,
        engagement.id,
        Origin.parse("https://example.com"),
        "user_a",
        f'{{"cookies":[{{"name":"session","value":"{secret}","domain":"example.com","path":"/"}}],"origins":[]}}'.encode(),
        actor="operator",
        correlation_id=uuid4(),
    )

    submission = await core.browser.capture(
        workspace.id,
        engagement.id,
        budget.id,
        "https://example.com/account",
        role="user_a",
        trace=True,
        max_requests=5,
        idempotency_key="browser-capture-1",
    )
    prepared = await core.actions.prepare(
        workspace.id,
        engagement.id,
        submission.input.action,
        origin=Origin.parse("https://example.com"),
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
        "browser-worker",
        origin=Origin.parse("https://example.com"),
        actor="operator",
        correlation_id=uuid4(),
    )
    executed = await core.core_activities.execute_action(submission.input, 1)
    assert executed.outcome == ExecutorOutcome.SUCCEEDED, executed.reason
    repeated = await core.core_activities.execute_action(submission.input, 1)
    completed = await core.core_activities.complete_action(submission.input, dispatch, executed)

    assert completed.state == ExecutionState.SUCCEEDED
    assert repeated.observation_id == executed.observation_id
    assert len(engine.requests) == 1
    storage = engine.requests[0].storage_state
    assert storage["cookies"][0]["value"] == secret

    async with InMemoryUnitOfWork(core.state) as uow:
        observation = await uow.observations.get(workspace.id, executed.observation_id)
        assert observation is not None
        evidence = [await uow.evidence.get(workspace.id, item) for item in observation.evidence_ids]
        assert all(item is not None for item in evidence)
        dom_raw = next(
            item for item in evidence if item.artifact.media_type == "text/html" and item.redaction_of is None
        )
        dom_redacted = next(
            item for item in evidence if item.artifact.media_type == "text/html" and item.redaction_of == dom_raw.id
        )
        assert secret.encode() in await core.artifacts.get(dom_raw.artifact)
        assert secret.encode() not in await core.artifacts.get(dom_redacted.artifact)
        metadata = next(
            item
            for item in evidence
            if item.artifact.media_type == "application/json" and item.redaction_of is not None
        )
        metadata_bytes = await core.artifacts.get(metadata.artifact)
        assert secret.encode() not in metadata_bytes
        coverage = await uow.coverage.list(workspace.id, engagement.id)
        assert len(coverage) == 1 and coverage[0].state == CoverageState.COVERED
        browser_event = next(event for event in core.state.events if event.event_type == "browser.captured")
        assert browser_event.payload["request_count"] == 3
        assert browser_event.payload["trace"] is True
        assert all(secret.encode() not in event.to_canonical_bytes() for event in core.state.events)
        await uow.commit()
