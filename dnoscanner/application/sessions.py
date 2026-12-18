from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from datetime import timedelta
from uuid import UUID, uuid4

from pydantic import ValidationError

from dnoscanner.application.errors import AggregateNotFound, OptimisticConcurrencyError
from dnoscanner.application.unit_of_work import UnitOfWork
from dnoscanner.contracts.events import EventEnvelope
from dnoscanner.contracts.storage import StorageState
from dnoscanner.domain.common import Fingerprint, deterministic_id
from dnoscanner.domain.engagement import Origin
from dnoscanner.domain.errors import InvalidTransition
from dnoscanner.domain.ids import EngagementId, SessionId, WorkspaceId
from dnoscanner.domain.secrets import SecretRef
from dnoscanner.domain.session import Session, SessionCredential, SessionMode, SessionStatus
from dnoscanner.ports.clock import Clock
from dnoscanner.ports.http import HttpRequestData, HttpResponseData
from dnoscanner.ports.secrets import SecretVault
from dnoscanner.ports.sessions import SessionStrategy, SessionUpdate


class SessionError(RuntimeError):
    pass


class SessionBroker:
    def __init__(
        self,
        uow_factory: Callable[[], UnitOfWork],
        vault: SecretVault,
        strategies: tuple[SessionStrategy, ...],
        clock: Clock,
    ) -> None:
        self._uow_factory = uow_factory
        self._vault = vault
        self._strategies = {strategy.name: strategy for strategy in strategies}
        if len(self._strategies) != len(strategies):
            raise ValueError("Session strategy names must be unique")
        self._clock = clock
        self._locks: dict[SessionId, asyncio.Lock] = {}
        self._locks_guard = asyncio.Lock()

    async def prepare(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        origin: Origin,
        role: str,
        *,
        actor: str,
        correlation_id: UUID,
    ) -> Session:
        session = await self._get(workspace_id, engagement_id, origin, role)
        strategy = self._strategy(session)
        validation = await strategy.validate(session)
        identity_matches = (
            validation.identity_marker_hash is None
            or session.identity_marker_hash is None
            or validation.identity_marker_hash == session.identity_marker_hash
        )
        if validation.valid and identity_matches:
            session.assert_usable(origin, role)
            return session
        if session.mode != SessionMode.MAINTAIN:
            raise SessionError(validation.reason or "Session is invalid and automatic maintenance is disabled")
        if session.status == SessionStatus.ACTIVE:
            async with self._uow_factory() as uow:
                current = await uow.sessions.get(workspace_id, session.id)
                if current is None:
                    raise AggregateNotFound("session", session.id)
                invalidated = current.invalidate(validation.reason or "Session identity mismatch", self._clock.now())
                await uow.sessions.save(workspace_id, invalidated, current.version)
                await self._append_event(uow, workspace_id, invalidated, "session.invalidated", actor, correlation_id)
                await uow.commit()
        return await self.refresh(
            workspace_id, session.id, expected_version=None, actor=actor, correlation_id=correlation_id
        )

    async def refresh(
        self,
        workspace_id: WorkspaceId,
        session_id: SessionId,
        *,
        expected_version: int | None,
        actor: str,
        correlation_id: UUID,
    ) -> Session:
        lock = await self._lock(session_id)
        async with lock:
            deadline = time.monotonic() + 30
            while True:
                async with self._uow_factory() as uow:
                    current = await uow.sessions.get(workspace_id, session_id)
                    if current is None:
                        raise AggregateNotFound("session", session_id)
                    if (
                        expected_version is not None
                        and current.version > expected_version
                        and current.status == SessionStatus.ACTIVE
                        and current.refresh_owner is None
                    ):
                        return current
                    owner = f"session-refresh-{uuid4().hex}"
                    now = self._clock.now()
                    try:
                        leased = current.begin_refresh(owner, now + timedelta(seconds=30), now)
                        await uow.sessions.save(workspace_id, leased, current.version)
                        await self._append_event(
                            uow, workspace_id, leased, "session.refresh_started", actor, correlation_id
                        )
                        await uow.commit()
                    except (InvalidTransition, OptimisticConcurrencyError):
                        await uow.rollback()
                        if current.refresh_owner is None and current.status == SessionStatus.ACTIVE:
                            return current
                        if time.monotonic() >= deadline:
                            raise SessionError("Timed out waiting for session refresh") from None
                        await asyncio.sleep(0.05)
                        continue
                break
            strategy = self._strategy(leased)
            try:
                update = await strategy.refresh(leased)
                if not update.secret_refs and not update.credentials:
                    raise SessionError("Refresh strategy returned no credentials")
                await self._detect_reuse(leased, update)
            except Exception as exc:
                async with self._uow_factory() as uow:
                    current = await uow.sessions.get(workspace_id, session_id)
                    if current is not None and current.refresh_owner == owner:
                        failed = current.fail_refresh(owner, type(exc).__name__, self._clock.now())
                        await uow.sessions.save(workspace_id, failed, current.version)
                        await self._append_event(
                            uow, workspace_id, failed, "session.refresh_failed", actor, correlation_id
                        )
                        await uow.commit()
                raise SessionError(f"Session refresh failed: {type(exc).__name__}") from exc
            async with self._uow_factory() as uow:
                current = await uow.sessions.get(workspace_id, session_id)
                if current is None:
                    raise AggregateNotFound("session", session_id)
                completed = current.complete_refresh(
                    owner,
                    update.secret_refs or current.secret_refs,
                    update.credentials or current.credentials,
                    self._clock.now(),
                    identity_marker_hash=update.identity_marker_hash,
                )
                await uow.sessions.save(workspace_id, completed, current.version)
                await self._append_event(uow, workspace_id, completed, "session.refreshed", actor, correlation_id)
                await uow.commit()
            return completed

    async def before_request(self, session: Session, request: HttpRequestData) -> HttpRequestData:
        return await self._strategy(session).before_request(session, request)

    async def after_response(
        self,
        workspace_id: WorkspaceId,
        session_id: SessionId,
        response: HttpResponseData,
        *,
        actor: str,
        correlation_id: UUID,
    ) -> Session:
        async with self._uow_factory() as uow:
            session = await uow.sessions.get(workspace_id, session_id)
            if session is None:
                raise AggregateNotFound("session", session_id)
            strategy = self._strategy(session)
            update = await strategy.after_response(session, response)
            if update is not None:
                await self._detect_reuse(session, update)
                updated = session.rotate(
                    update.secret_refs or session.secret_refs,
                    self._clock.now(),
                    credentials=update.credentials or session.credentials,
                    identity_marker_hash=update.identity_marker_hash,
                )
                event_type = "session.rotated"
            elif strategy.challenge(response) and session.status == SessionStatus.ACTIVE:
                updated = session.invalidate(f"Authentication challenge: {response.status_code}", self._clock.now())
                event_type = "session.invalidated"
            else:
                return session
            await uow.sessions.save(workspace_id, updated, session.version)
            await self._append_event(uow, workspace_id, updated, event_type, actor, correlation_id)
            await uow.commit()
            return updated

    async def set_mode(
        self,
        workspace_id: WorkspaceId,
        session_id: SessionId,
        mode: SessionMode,
        *,
        actor: str,
        correlation_id: UUID,
    ) -> Session:
        async with self._uow_factory() as uow:
            session = await uow.sessions.get(workspace_id, session_id)
            if session is None:
                raise AggregateNotFound("session", session_id)
            updated = session.set_mode(mode, self._clock.now())
            await uow.sessions.save(workspace_id, updated, session.version)
            await self._append_event(uow, workspace_id, updated, "session.mode_changed", actor, correlation_id)
            await uow.commit()
            return updated

    async def _detect_reuse(self, session: Session, update: SessionUpdate) -> None:
        previous = {ref.id: ref for ref in session.all_secret_refs}
        for reference in (*update.secret_refs, *(item.secret_ref for item in update.credentials)):
            old = previous.get(reference.id)
            if old is None or old.version == reference.version:
                continue
            old_value = await self._vault.material(old, capability="session.refresh")
            new_value = await self._vault.material(reference, capability="session.refresh")
            if old_value == new_value:
                raise SessionError(f"Secret reuse detected for {reference.id}")

    async def _get(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        origin: Origin,
        role: str,
    ) -> Session:
        async with self._uow_factory() as uow:
            session = await uow.sessions.get_by_role_origin(workspace_id, engagement_id, role, origin)
            await uow.commit()
        if session is None:
            raise AggregateNotFound("session", engagement_id)
        return session

    async def _lock(self, session_id: SessionId) -> asyncio.Lock:
        async with self._locks_guard:
            return self._locks.setdefault(session_id, asyncio.Lock())

    def _strategy(self, session: Session) -> SessionStrategy:
        try:
            return self._strategies[session.strategy]
        except KeyError as exc:
            raise SessionError(f"Session strategy is unavailable: {session.strategy}") from exc

    @staticmethod
    async def _append_event(
        uow: UnitOfWork,
        workspace_id: WorkspaceId,
        session: Session,
        event_type: str,
        actor: str,
        correlation_id: UUID,
    ) -> None:
        await uow.events.append(
            workspace_id,
            EventEnvelope.create(
                event_type=event_type,
                schema_version=1,
                occurred_at=session.updated_at,
                workspace_id=workspace_id,
                engagement_id=session.engagement_id,
                aggregate_type="session",
                aggregate_id=session.id,
                aggregate_version=session.version,
                actor=actor,
                correlation_id=correlation_id,
                payload={"role": session.role, "origin": session.origin.key, "status": session.status.value},
            ),
        )


class StorageStateService:
    def __init__(
        self,
        uow_factory: Callable[[], UnitOfWork],
        vault: SecretVault,
        clock: Clock,
    ) -> None:
        self._uow_factory = uow_factory
        self._vault = vault
        self._clock = clock

    async def import_bytes(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        origin: Origin,
        role: str,
        payload: bytes,
        *,
        actor: str,
        correlation_id: UUID,
    ) -> Session:
        try:
            state = StorageState.model_validate_json(payload)
        except ValidationError as exc:
            raise ValueError(f"Invalid Playwright storage state: {exc}") from exc
        now = self._clock.now()
        source_hash = Fingerprint.for_bytes(payload)
        credentials: list[SessionCredential] = []
        for cookie in state.cookies:
            self._validate_cookie(origin, cookie.domain, cookie.path)
            reference = await self._create_secret(
                engagement_id, source_hash, f"cookie:{cookie.domain}:{cookie.path}:{cookie.name}", cookie.value
            )
            credentials.append(SessionCredential(cookie.name, "cookie", reference, cookie.domain, cookie.path))
        for storage_origin in state.origins:
            if Origin.parse(storage_origin.origin) != origin:
                continue
            for item in storage_origin.localStorage:
                reference = await self._create_secret(
                    engagement_id, source_hash, f"storage:{origin.key}:{item.name}", item.value
                )
                credentials.append(SessionCredential(item.name, "storage", reference, path=origin.key))
        if not credentials:
            raise ValueError("Storage state contains no credentials for the selected origin")
        session_id = SessionId(deterministic_id("dnoscanner.session.v1", (str(engagement_id), role, origin.key)))
        async with self._uow_factory() as uow:
            engagement = await uow.engagements.get(workspace_id, engagement_id)
            if engagement is None:
                raise AggregateNotFound("engagement", engagement_id)
            existing = await uow.sessions.get_by_role_origin(workspace_id, engagement_id, role, origin)
            event_type = "session.created"
            if existing is None:
                session = Session.create(
                    engagement_id,
                    role,
                    origin,
                    credentials=tuple(credentials),
                    session_id=session_id,
                    created_at=now,
                )
                await uow.sessions.add(workspace_id, session)
            else:
                merged = {(item.kind, item.name, item.domain, item.path): item for item in existing.credentials} | {
                    (item.kind, item.name, item.domain, item.path): item for item in credentials
                }
                updated_credentials = tuple(merged.values())
                if existing.credentials == updated_credentials:
                    return existing
                session = existing.rotate(
                    existing.secret_refs,
                    now,
                    credentials=updated_credentials,
                    identity_marker_hash=existing.identity_marker_hash,
                )
                await uow.sessions.save(workspace_id, session, existing.version)
                event_type = "session.refreshed"
            await SessionBroker._append_event(uow, workspace_id, session, event_type, actor, correlation_id)
            await uow.commit()
            return session

    async def _create_secret(
        self,
        engagement_id: EngagementId,
        source_hash: Fingerprint,
        name: str,
        value: str,
    ) -> SecretRef:
        identifier = deterministic_id("dnoscanner.storage.secret.v1", (source_hash.value, name)).hex
        return await self._vault.create(engagement_id, value.encode("utf-8"), secret_id=identifier)

    @staticmethod
    def _validate_cookie(origin: Origin, domain: str, path: str) -> None:
        normalized = domain.lstrip(".").lower()
        if origin.host != normalized and not origin.host.endswith(f".{normalized}"):
            raise ValueError(f"Cookie domain {domain} does not match {origin.host}")
        if not path.startswith("/"):
            raise ValueError("Cookie path must be absolute")
