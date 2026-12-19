from __future__ import annotations

import asyncio
import smtplib
import socket
from datetime import datetime
from pathlib import Path
from uuid import uuid4

import dns.message
import dns.rcode
import pytest

from dnoscanner.application.evidence import EvidenceService
from dnoscanner.application.oob import OOBService
from dnoscanner.domain.engagement import Engagement, Goal, Scope
from dnoscanner.domain.ids import new_id
from dnoscanner.domain.oob import OOBKind, OOBStatus
from dnoscanner.infrastructure.artifacts.local import LocalArtifactStore
from dnoscanner.infrastructure.oob_dns import DNSCallbackServer
from dnoscanner.infrastructure.oob_email import EmailCallbackServer
from dnoscanner.infrastructure.persistence.memory import InMemoryState, InMemoryUnitOfWork


class FixedClock:
    def __init__(self, now: datetime) -> None:
        self.value = now

    def now(self) -> datetime:
        return self.value


def make_service(scope: Scope, now: datetime, root: Path):
    state = InMemoryState()
    engagement = (
        Engagement.create(new_id(), "shop", scope, created_at=now)
        .with_goals((Goal.create("OOB", "Callback evidence"),), now)
        .mark_ready(now)
        .start(now)
    )
    service = OOBService(
        lambda: InMemoryUnitOfWork(state),
        EvidenceService(lambda: InMemoryUnitOfWork(state), LocalArtifactStore(root), FixedClock(now)),
        FixedClock(now),
    )
    return state, engagement, service


@pytest.mark.asyncio
async def test_real_dns_callback_correlates_and_persists_query(scope: Scope, now: datetime, tmp_path: Path) -> None:
    state, engagement, service = make_service(scope, now, tmp_path)
    async with InMemoryUnitOfWork(state) as uow:
        await uow.engagements.add(engagement.workspace_id, engagement)
        await uow.commit()
    interaction = await service.register(
        engagement.workspace_id, engagement.id, OOBKind.DNS, actor="agent", correlation_id=uuid4()
    )
    server = DNSCallbackServer(service, "oob.test")
    await server.start()
    query = dns.message.make_query(f"{engagement.workspace_id}.{interaction.id}.oob.test", dns.rdatatype.A)

    def exchange() -> bytes:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
            client.settimeout(2)
            client.sendto(query.to_wire(), ("127.0.0.1", server.port))
            response, _ = client.recvfrom(4096)
            return response

    try:
        response = dns.message.from_wire(await asyncio.to_thread(exchange))
        completed = await service.wait(engagement.workspace_id, interaction.id, timeout_seconds=1)
    finally:
        await server.stop()

    assert response.rcode() == dns.rcode.NOERROR
    assert completed.status is OOBStatus.RECEIVED and completed.kind is OOBKind.DNS
    assert all(query.to_wire() not in event.to_canonical_bytes() for event in state.events)


@pytest.mark.asyncio
async def test_real_smtp_callback_correlates_by_recipient(scope: Scope, now: datetime, tmp_path: Path) -> None:
    state, engagement, service = make_service(scope, now, tmp_path)
    async with InMemoryUnitOfWork(state) as uow:
        await uow.engagements.add(engagement.workspace_id, engagement)
        await uow.commit()
    interaction = await service.register(
        engagement.workspace_id, engagement.id, OOBKind.EMAIL, actor="agent", correlation_id=uuid4()
    )
    server = EmailCallbackServer(service, "oob.test")
    server.start()
    recipient = f"{engagement.workspace_id}.{interaction.id}@oob.test"
    payload = b"Subject: OOB\r\n\r\nraw-email-secret"

    def send() -> None:
        with smtplib.SMTP("127.0.0.1", server.port, timeout=2) as client:
            refused = client.sendmail("sender@example.test", [recipient], payload)
            assert refused == {}

    try:
        await asyncio.to_thread(send)
        completed = await service.wait(engagement.workspace_id, interaction.id, timeout_seconds=1)
    finally:
        server.stop()

    assert completed.status is OOBStatus.RECEIVED and completed.kind is OOBKind.EMAIL
    assert all(b"raw-email-secret" not in event.to_canonical_bytes() for event in state.events)
