from __future__ import annotations

import asyncio
from datetime import datetime
from uuid import uuid4

import pytest

from dnoscanner.application.sessions import SessionBroker, StorageStateService
from dnoscanner.domain.engagement import Engagement, Origin, Scope
from dnoscanner.domain.ids import EngagementId, WorkspaceId, new_id
from dnoscanner.domain.secrets import SecretRef
from dnoscanner.domain.session import Session, SessionCredential, SessionMode, SessionStatus
from dnoscanner.infrastructure.persistence.memory import InMemoryState, InMemoryUnitOfWork
from dnoscanner.infrastructure.secrets.memory import InMemorySecretVault
from dnoscanner.infrastructure.sessions.static import StaticSessionStrategy
from dnoscanner.ports.http import HttpRequestData
from dnoscanner.ports.sessions import SessionUpdate, SessionValidation


class FixedClock:
    def __init__(self, now: datetime) -> None:
        self.value = now

    def now(self) -> datetime:
        return self.value


class RotatingStrategy(StaticSessionStrategy):
    name = "rotating"

    def __init__(self, vault: InMemorySecretVault, reference: SecretRef) -> None:
        self.vault = vault
        self.reference = reference
        self.calls = 0

    async def validate(self, session: Session) -> SessionValidation:
        return SessionValidation(valid=True)

    async def refresh(self, session: Session) -> SessionUpdate:
        self.calls += 1
        await asyncio.sleep(0.01)
        rotated = await self.vault.rotate(self.reference, f"token-{self.calls}".encode())
        credential = SessionCredential("session", "cookie", rotated)
        return SessionUpdate(credentials=(credential,))


async def setup_session(now: datetime):
    state = InMemoryState()
    vault = InMemorySecretVault()
    engagement_id = EngagementId(new_id())
    workspace_id = WorkspaceId(new_id())
    origin = Origin.parse("https://example.com")
    reference = await vault.create(engagement_id, b"token-0")
    strategy = RotatingStrategy(vault, reference)
    session = Session.create(
        engagement_id,
        "user_a",
        origin,
        credentials=(SessionCredential("session", "cookie", reference),),
        strategy=strategy.name,
        created_at=now,
    )
    async with InMemoryUnitOfWork(state) as uow:
        await uow.sessions.add(workspace_id, session)
        await uow.commit()
    broker = SessionBroker(lambda: InMemoryUnitOfWork(state), vault, (strategy,), FixedClock(now))
    return state, vault, broker, session, workspace_id, engagement_id, origin


@pytest.mark.asyncio
async def test_refresh_is_single_flight_and_monotonic(now: datetime) -> None:
    state, vault, broker, session, workspace_id, _, _ = await setup_session(now)

    refreshed = await asyncio.gather(
        *[
            broker.refresh(
                workspace_id,
                session.id,
                expected_version=session.version,
                actor="worker",
                correlation_id=uuid4(),
            )
            for _ in range(5)
        ]
    )

    assert {item.version for item in refreshed} == {3}
    assert broker._strategies["rotating"].calls == 1
    async with InMemoryUnitOfWork(state) as uow:
        current = await uow.sessions.get(workspace_id, session.id)
        assert current is not None and current.refresh_owner is None
        reference = current.credentials[0].secret_ref
        assert reference.version == 2
        assert await vault.material(reference, capability="session.refresh") == b"token-1"
        await uow.commit()


@pytest.mark.asyncio
async def test_freeze_does_not_refresh(now: datetime) -> None:
    _, _, broker, session, workspace_id, engagement_id, origin = await setup_session(now)
    frozen = await broker.set_mode(
        workspace_id, session.id, SessionMode.FREEZE, actor="operator", correlation_id=uuid4()
    )
    prepared = await broker.prepare(
        workspace_id, engagement_id, origin, "user_a", actor="worker", correlation_id=uuid4()
    )

    assert prepared == frozen
    assert broker._strategies["rotating"].calls == 0


@pytest.mark.asyncio
async def test_storage_state_import_is_idempotent_and_role_bound(now: datetime, scope: Scope) -> None:
    state = InMemoryState()
    vault = InMemorySecretVault()
    workspace_id = WorkspaceId(new_id())
    origin = Origin.parse("https://example.com")
    service = StorageStateService(lambda: InMemoryUnitOfWork(state), vault, FixedClock(now))
    engagement = Engagement.create(workspace_id, "shop", scope, created_at=now)
    async with InMemoryUnitOfWork(state) as uow:
        await uow.engagements.add(workspace_id, engagement)
        await uow.commit()
    payload = b'{"cookies":[{"name":"session","value":"raw-cookie","domain":"example.com","path":"/"}],"origins":[]}'

    first = await service.import_bytes(
        workspace_id,
        engagement.id,
        origin,
        "user_a",
        payload,
        actor="operator",
        correlation_id=uuid4(),
    )
    second = await service.import_bytes(
        workspace_id,
        engagement.id,
        origin,
        "user_a",
        payload,
        actor="operator",
        correlation_id=uuid4(),
    )

    assert first == second
    assert first.status == SessionStatus.ACTIVE
    reference = first.credentials[0].secret_ref
    assert await vault.material(reference, capability="http.replay") == b"raw-cookie"
    assert all(b"raw-cookie" not in event.to_canonical_bytes() for event in state.events)


@pytest.mark.asyncio
async def test_static_session_hooks_preserve_request(now: datetime) -> None:
    _, _, broker, session, *_ = await setup_session(now)
    request = HttpRequestData(method="GET", url="https://example.com")
    assert await broker.before_request(session, request) == request
