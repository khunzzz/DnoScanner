from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from enum import StrEnum

from pydantic.dataclasses import dataclass

from .common import require_text, require_utc, utc_now
from .engagement import Origin
from .errors import InvalidTransition, InvariantViolation
from .ids import EngagementId, SessionId, new_id
from .secrets import SecretRef


class SessionMode(StrEnum):
    MAINTAIN = "maintain"
    FREEZE = "freeze"
    OBSERVE = "observe"
    REVOKE = "revoke"


class SessionStatus(StrEnum):
    ACTIVE = "active"
    INVALID = "invalid"
    BLOCKED = "blocked"
    REVOKED = "revoked"


@dataclass(frozen=True, slots=True)
class SessionCredential:
    name: str
    kind: str
    secret_ref: SecretRef
    domain: str = ""
    path: str = "/"

    def __post_init__(self) -> None:
        require_text(self.name, "credential name")
        if self.kind not in {"header", "cookie", "storage"}:
            raise InvariantViolation("Unknown session credential kind")
        if self.kind == "storage" and not self.path.startswith("/"):
            raise InvariantViolation("Storage credential path must be origin-relative")


@dataclass(frozen=True, slots=True)
class Session:
    id: SessionId
    engagement_id: EngagementId
    role: str
    origin: Origin
    mode: SessionMode
    status: SessionStatus
    secret_refs: tuple[SecretRef, ...]
    identity_marker_hash: str | None
    created_at: datetime
    updated_at: datetime
    version: int = 1
    strategy: str = "static"
    reason: str | None = None
    credentials: tuple[SessionCredential, ...] = ()
    refresh_owner: str | None = None
    refresh_expires_at: datetime | None = None

    def __post_init__(self) -> None:
        require_text(self.role, "session role")
        require_text(self.strategy, "session strategy")
        require_utc(self.created_at, "session creation time")
        require_utc(self.updated_at, "session update time")
        if self.updated_at < self.created_at:
            raise InvariantViolation("Session update cannot precede creation")
        if self.version < 1:
            raise InvariantViolation("Session version must be positive")
        if self.mode == SessionMode.REVOKE and self.status != SessionStatus.REVOKED:
            raise InvariantViolation("Revoke mode requires revoked status")
        if self.status == SessionStatus.ACTIVE and not self.all_secret_refs:
            raise InvariantViolation("Active session requires secret references")
        if len({ref.id for ref in self.all_secret_refs}) != len(self.all_secret_refs):
            raise InvariantViolation("Session secret references must be unique")
        for ref in self.all_secret_refs:
            if ref.engagement_id != self.engagement_id:
                raise InvariantViolation("Session and secret must belong to the same engagement")
        if self.identity_marker_hash is not None and len(self.identity_marker_hash) != 64:
            raise InvariantViolation("Identity marker must be stored as SHA-256")
        if (self.refresh_owner is None) != (self.refresh_expires_at is None):
            raise InvariantViolation("Refresh owner and expiry must be set together")
        if self.refresh_expires_at is not None:
            require_utc(self.refresh_expires_at, "refresh expiry")

    @classmethod
    def create(
        cls,
        engagement_id: EngagementId,
        role: str,
        origin: Origin,
        secret_refs: tuple[SecretRef, ...] = (),
        *,
        credentials: tuple[SessionCredential, ...] = (),
        identity_marker_hash: str | None = None,
        mode: SessionMode = SessionMode.MAINTAIN,
        strategy: str = "static",
        session_id: SessionId | None = None,
        created_at: datetime | None = None,
    ) -> Session:
        now = created_at or utc_now()
        return cls(
            session_id or SessionId(new_id()),
            engagement_id,
            role,
            origin,
            mode,
            SessionStatus.ACTIVE,
            secret_refs,
            identity_marker_hash,
            now,
            now,
            strategy=strategy,
            credentials=credentials,
        )

    @property
    def all_secret_refs(self) -> tuple[SecretRef, ...]:
        return (*self.secret_refs, *(credential.secret_ref for credential in self.credentials))

    @property
    def can_refresh(self) -> bool:
        return self.mode == SessionMode.MAINTAIN and self.status in {SessionStatus.ACTIVE, SessionStatus.INVALID}

    def rotate(
        self,
        secret_refs: tuple[SecretRef, ...],
        now: datetime,
        *,
        credentials: tuple[SessionCredential, ...] | None = None,
        identity_marker_hash: str | None = None,
    ) -> Session:
        if not self.can_refresh:
            raise InvalidTransition(f"Session cannot refresh in {self.mode}/{self.status}")
        updated_credentials = self.credentials if credentials is None else credentials
        self._validate_rotation(secret_refs, updated_credentials)
        return self._change(
            now,
            secret_refs=secret_refs,
            credentials=updated_credentials,
            status=SessionStatus.ACTIVE,
            identity_marker_hash=identity_marker_hash,
            reason=None,
        )

    def begin_refresh(self, owner: str, expires_at: datetime, now: datetime) -> Session:
        require_text(owner, "refresh owner")
        require_utc(expires_at, "refresh expiry")
        require_utc(now, "refresh start")
        if expires_at <= now:
            raise InvariantViolation("Refresh expiry must be in the future")
        if not self.can_refresh:
            raise InvalidTransition(f"Session cannot refresh in {self.mode}/{self.status}")
        if self.refresh_expires_at is not None and self.refresh_expires_at > now:
            raise InvalidTransition("Session refresh is already in progress")
        return self._change(now, refresh_owner=owner, refresh_expires_at=expires_at)

    def complete_refresh(
        self,
        owner: str,
        secret_refs: tuple[SecretRef, ...],
        credentials: tuple[SessionCredential, ...],
        now: datetime,
        *,
        identity_marker_hash: str | None = None,
    ) -> Session:
        self._assert_refresh(owner, now)
        self._validate_rotation(secret_refs, credentials)
        return self._change(
            now,
            secret_refs=secret_refs,
            credentials=credentials,
            status=SessionStatus.ACTIVE,
            identity_marker_hash=identity_marker_hash,
            reason=None,
            refresh_owner=None,
            refresh_expires_at=None,
        )

    def fail_refresh(self, owner: str, reason: str, now: datetime) -> Session:
        self._assert_refresh(owner, now)
        require_text(reason, "refresh failure reason")
        return self._change(
            now,
            status=SessionStatus.INVALID,
            reason=reason,
            refresh_owner=None,
            refresh_expires_at=None,
        )

    def invalidate(self, reason: str, now: datetime) -> Session:
        require_text(reason, "session invalidation reason")
        self._require_active()
        return self._change(now, status=SessionStatus.INVALID, reason=reason)

    def block(self, reason: str, now: datetime) -> Session:
        require_text(reason, "session block reason")
        if self.status == SessionStatus.REVOKED:
            raise InvalidTransition("Revoked session cannot be blocked")
        return self._change(now, status=SessionStatus.BLOCKED, reason=reason)

    def set_mode(self, mode: SessionMode, now: datetime) -> Session:
        if self.status == SessionStatus.REVOKED and mode != SessionMode.REVOKE:
            raise InvalidTransition("Revoked session cannot change mode")
        if mode == SessionMode.REVOKE:
            return self._change(now, mode=mode, status=SessionStatus.REVOKED, reason="Revoked by operator")
        return self._change(now, mode=mode)

    def assert_usable(self, origin: Origin, role: str) -> None:
        if self.origin != origin or self.role != role:
            raise InvalidTransition("Session is bound to another origin or role")
        if self.status != SessionStatus.ACTIVE or self.mode == SessionMode.REVOKE:
            raise InvalidTransition(f"Session is not usable in {self.mode}/{self.status}")

    def _validate_rotation(
        self,
        secret_refs: tuple[SecretRef, ...],
        credentials: tuple[SessionCredential, ...],
    ) -> None:
        if not secret_refs and not credentials:
            raise InvariantViolation("Refreshed session requires secret references")
        current_refs = (*secret_refs, *(credential.secret_ref for credential in credentials))
        for previous in self.all_secret_refs:
            current = next((ref for ref in current_refs if ref.id == previous.id), None)
            if current is not None and current.version < previous.version:
                raise InvariantViolation("Session secret version cannot move backwards")

    def _assert_refresh(self, owner: str, now: datetime) -> None:
        if self.refresh_owner != owner or self.refresh_expires_at is None:
            raise InvalidTransition("Session refresh lease belongs to another worker")
        if self.refresh_expires_at <= now:
            raise InvalidTransition("Session refresh lease has expired")

    def _require_active(self) -> None:
        if self.status != SessionStatus.ACTIVE:
            raise InvalidTransition(f"Session must be active; current status is {self.status}")

    def _change(self, now: datetime, **changes: object) -> Session:
        require_utc(now, "session update time")
        if now < self.updated_at:
            raise InvariantViolation("Session time cannot move backwards")
        return replace(self, **changes, version=self.version + 1, updated_at=now)  # type: ignore[arg-type]
