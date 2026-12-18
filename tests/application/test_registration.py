from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

from dnoscanner.composition import in_memory_web
from dnoscanner.contracts.browser import BrowserCapture
from dnoscanner.contracts.mailbox import MailMessageSummary
from dnoscanner.contracts.registration import RegistrationBrowserResult, RegistrationRequest
from dnoscanner.domain.budget import Usage
from dnoscanner.domain.engagement import Goal, Origin, Scope
from dnoscanner.domain.identity import IdentityStatus
from dnoscanner.domain.ledger import ExecutionState
from dnoscanner.infrastructure.persistence.memory import InMemoryUnitOfWork
from dnoscanner.ports.execution import ExecutorOutcome


class FixedClock:
    def __init__(self, now: datetime) -> None:
        self.value = now

    def now(self) -> datetime:
        return self.value


class FakeMailbox:
    async def allocate_mailbox(self, email: str) -> str:
        return email

    async def wait_message(self, filter, timeout_seconds: float) -> MailMessageSummary:
        return MailMessageSummary(id="message-1", subject="OTP", recipients=(filter.recipient,))

    async def read_message(self, message_id: str) -> bytes:
        return b"123456"

    async def extract_otp(self, message_id: str) -> str:
        return "123456"

    async def extract_links(self, message_id: str) -> tuple[str, ...]:
        return ()

    async def delete(self, message_id: str) -> None:
        return None

    async def retain(self, message_id: str) -> None:
        return None


class FakeBrowser:
    def __init__(self) -> None:
        self.requests = []

    async def register(self, request: RegistrationRequest, challenge) -> RegistrationBrowserResult:
        self.requests.append(request)
        result = await challenge()
        assert result.otp == "123456"
        assert request.password
        return RegistrationBrowserResult(
            capture=BrowserCapture(
                screenshot=b"\x89PNG",
                dom=b"<html>registered</html>",
                final_url=request.url,
                title="Registered",
                status_code=200,
                request_count=1,
            ),
            storage_state={
                "cookies": [
                    {
                        "name": "session",
                        "value": "registered-secret",
                        "domain": "example.com",
                        "path": "/",
                    }
                ],
                "origins": [],
            },
            success=True,
        )


class NoTransport:
    async def send(self, *args, **kwargs):
        raise AssertionError("Unexpected HTTP replay")


@pytest.mark.asyncio
async def test_registration_uses_approval_mailbox_session_and_cleanup_ledger(
    scope: Scope,
    now: datetime,
    tmp_path: Path,
) -> None:
    browser = FakeBrowser()
    core = in_memory_web(
        tmp_path / "artifacts",
        FixedClock(now),
        transport=NoTransport(),
        mailbox=FakeMailbox(),
        registration_browser=browser,
    )
    workspace = await core.engagements.create_workspace("client", actor="operator", correlation_id=uuid4())
    engagement = await core.engagements.create_engagement(
        workspace.id,
        "shop",
        scope,
        (Goal.create("Registration", "Create test role"),),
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
        workspace.id,
        engagement.id,
        Usage(actions=2, side_effects=2, requests=10),
        actor="operator",
        correlation_id=uuid4(),
    )

    submission = await core.registration.create(
        workspace.id,
        engagement.id,
        budget.id,
        "https://example.com/register",
        role="user_a",
        idempotency_key="registration-1",
    )
    prepared = await core.actions.prepare(
        workspace.id,
        engagement.id,
        submission.input.action,
        approval_expires_at=now + timedelta(minutes=5),
        origin=Origin.parse("https://example.com"),
        actor="operator",
        correlation_id=uuid4(),
    )
    assert prepared.approval is not None and not browser.requests
    prepared = await core.actions.approve(
        workspace.id,
        engagement.id,
        prepared.execution.id,
        prepared.approval.id,
        prepared.execution.version,
        prepared.approval.version,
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
        "registration-worker",
        origin=Origin.parse("https://example.com"),
        actor="operator",
        correlation_id=uuid4(),
    )
    executed = await core.core_activities.execute_action(submission.input, 1)
    completed = await core.core_activities.complete_action(submission.input, dispatch, executed)

    assert executed.outcome == ExecutorOutcome.SUCCEEDED, executed.reason
    assert completed.state == ExecutionState.SUCCEEDED
    assert len(browser.requests) == 1
    async with InMemoryUnitOfWork(core.state) as uow:
        identities = await uow.identities.list(workspace.id, engagement.id)
        sessions = await uow.sessions.list(workspace.id, engagement.id)
        assert len(identities) == 1 and identities[0].status == IdentityStatus.REGISTERED
        assert identities[0].cleanup_required
        assert len(sessions) == 1 and sessions[0].role == "user_a"
        assert all(b"123456" not in event.to_canonical_bytes() for event in core.state.events)
        assert all(b"registered-secret" not in event.to_canonical_bytes() for event in core.state.events)
        await uow.commit()
