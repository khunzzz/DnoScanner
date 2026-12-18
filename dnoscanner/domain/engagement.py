from __future__ import annotations

import ipaddress
from dataclasses import replace
from datetime import datetime
from enum import StrEnum
from urllib.parse import urlsplit

from pydantic.dataclasses import dataclass

from .common import require_text, require_utc, utc_now
from .errors import InvalidTransition, InvariantViolation
from .ids import EngagementId, GoalId, WorkspaceId, new_id

Network = ipaddress.IPv4Network | ipaddress.IPv6Network
Address = ipaddress.IPv4Address | ipaddress.IPv6Address


@dataclass(frozen=True, slots=True)
class Origin:
    scheme: str
    host: str
    port: int

    def __post_init__(self) -> None:
        if self.scheme not in {"http", "https"}:
            raise InvariantViolation("Origin scheme must be http or https")
        require_text(self.host, "origin host")
        if not 1 <= self.port <= 65535:
            raise InvariantViolation("Origin port must be between 1 and 65535")

    @classmethod
    def parse(cls, value: str) -> Origin:
        try:
            parsed = urlsplit(value)
            port = parsed.port
        except ValueError as exc:
            raise InvariantViolation(f"Invalid origin: {value!r}") from exc
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise InvariantViolation("Origin must be an HTTP(S) URL")
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise InvariantViolation("Origin cannot contain credentials, query, or fragment")
        if parsed.path not in {"", "/"}:
            raise InvariantViolation("Origin cannot contain a path")
        try:
            host = parsed.hostname.rstrip(".").encode("idna").decode("ascii").lower()
        except UnicodeError as exc:
            raise InvariantViolation("Origin hostname is invalid") from exc
        return cls(parsed.scheme, host, port or (443 if parsed.scheme == "https" else 80))

    @property
    def key(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"{self.scheme}://{host}:{self.port}"


@dataclass(frozen=True, slots=True)
class TcpTarget:
    host: str
    port: int

    def __post_init__(self) -> None:
        require_text(self.host, "TCP host")
        if not 1 <= self.port <= 65535:
            raise InvariantViolation("TCP port must be between 1 and 65535")


@dataclass(frozen=True, slots=True)
class Scope:
    version: int
    authorization_confirmed: bool
    origins: tuple[Origin, ...]
    tcp_targets: tuple[TcpTarget, ...]
    networks: tuple[Network, ...]
    expires_at: datetime | None = None
    revoked_at: datetime | None = None

    def __post_init__(self) -> None:
        if self.version < 1:
            raise InvariantViolation("Scope version must be positive")
        if len(set(self.origins)) != len(self.origins) or len(set(self.tcp_targets)) != len(self.tcp_targets):
            raise InvariantViolation("Scope targets must be unique")
        if self.expires_at is not None:
            require_utc(self.expires_at, "scope expiry")
        if self.revoked_at is not None:
            require_utc(self.revoked_at, "scope revocation")

    def assert_active(self, now: datetime) -> None:
        require_utc(now, "now")
        if not self.authorization_confirmed:
            raise InvariantViolation("Scope authorization is not confirmed")
        if self.revoked_at is not None and self.revoked_at <= now:
            raise InvariantViolation("Scope has been revoked")
        if self.expires_at is not None and self.expires_at <= now:
            raise InvariantViolation("Scope has expired")
        if not self.origins and not self.tcp_targets:
            raise InvariantViolation("Scope must contain at least one target")

    def allows_origin(self, origin: Origin, now: datetime) -> bool:
        self.assert_active(now)
        return origin in self.origins

    def allows_tcp(self, target: TcpTarget, now: datetime) -> bool:
        self.assert_active(now)
        return target in self.tcp_targets

    def allows_address(self, address: Address) -> bool:
        return not self.networks or any(address in network for network in self.networks)


@dataclass(frozen=True, slots=True)
class Goal:
    id: GoalId
    statement: str
    success_criteria: str
    required: bool = True

    def __post_init__(self) -> None:
        require_text(self.statement, "goal statement")
        require_text(self.success_criteria, "goal success criteria")

    @classmethod
    def create(cls, statement: str, success_criteria: str, *, required: bool = True) -> Goal:
        return cls(GoalId(new_id()), statement, success_criteria, required)


class EngagementState(StrEnum):
    DRAFT = "draft"
    READY = "ready"
    RUNNING = "running"
    PAUSED = "paused"
    BLOCKED = "blocked"
    COMPLETED = "completed"
    ABORTED = "aborted"


@dataclass(frozen=True, slots=True)
class Workspace:
    id: WorkspaceId
    name: str
    archived: bool = False
    version: int = 1

    def __post_init__(self) -> None:
        require_text(self.name, "workspace name")
        if self.version < 1:
            raise InvariantViolation("Workspace version must be positive")

    @classmethod
    def create(cls, name: str) -> Workspace:
        return cls(WorkspaceId(new_id()), name)

    def archive(self) -> Workspace:
        if self.archived:
            return self
        return replace(self, archived=True, version=self.version + 1)


@dataclass(frozen=True, slots=True)
class Engagement:
    id: EngagementId
    workspace_id: WorkspaceId
    name: str
    scope: Scope
    goals: tuple[Goal, ...]
    state: EngagementState
    version: int
    created_at: datetime
    updated_at: datetime
    completion_reason: str | None = None

    def __post_init__(self) -> None:
        require_text(self.name, "engagement name")
        if self.version < 1:
            raise InvariantViolation("Engagement version must be positive")
        require_utc(self.created_at, "created_at")
        require_utc(self.updated_at, "updated_at")
        if self.updated_at < self.created_at:
            raise InvariantViolation("updated_at cannot precede created_at")

    @classmethod
    def create(
        cls,
        workspace_id: WorkspaceId,
        name: str,
        scope: Scope,
        *,
        created_at: datetime | None = None,
    ) -> Engagement:
        now = created_at or utc_now()
        return cls(
            EngagementId(new_id()),
            workspace_id,
            name,
            scope,
            (),
            EngagementState.DRAFT,
            1,
            now,
            now,
        )

    def with_goals(self, goals: tuple[Goal, ...], now: datetime) -> Engagement:
        self._require_state(EngagementState.DRAFT)
        if not goals:
            raise InvariantViolation("At least one goal is required")
        if len({goal.id for goal in goals}) != len(goals):
            raise InvariantViolation("Goals must be unique")
        return self._change(now, goals=goals)

    def replace_scope(self, scope: Scope, now: datetime) -> Engagement:
        self._require_state(EngagementState.DRAFT)
        if scope.version <= self.scope.version:
            raise InvariantViolation("Replacement scope must increase scope version")
        return self._change(now, scope=scope)

    def mark_ready(self, now: datetime) -> Engagement:
        self._require_state(EngagementState.DRAFT)
        if not self.goals:
            raise InvariantViolation("Engagement requires goals before it can be ready")
        self.scope.assert_active(now)
        return self._transition(EngagementState.READY, now)

    def start(self, now: datetime) -> Engagement:
        self._require_state(EngagementState.READY)
        self.scope.assert_active(now)
        return self._transition(EngagementState.RUNNING, now)

    def pause(self, now: datetime) -> Engagement:
        self._require_state(EngagementState.RUNNING)
        return self._transition(EngagementState.PAUSED, now)

    def resume(self, now: datetime) -> Engagement:
        self._require_state(EngagementState.PAUSED, EngagementState.BLOCKED)
        self.scope.assert_active(now)
        return self._transition(EngagementState.RUNNING, now)

    def block(self, reason: str, now: datetime) -> Engagement:
        self._require_state(EngagementState.RUNNING)
        require_text(reason, "block reason")
        return self._transition(EngagementState.BLOCKED, now, completion_reason=reason)

    def complete(self, reason: str, now: datetime) -> Engagement:
        self._require_state(EngagementState.RUNNING, EngagementState.BLOCKED)
        require_text(reason, "completion reason")
        return self._transition(EngagementState.COMPLETED, now, completion_reason=reason)

    def abort(self, reason: str, now: datetime) -> Engagement:
        self._require_state(
            EngagementState.DRAFT,
            EngagementState.READY,
            EngagementState.RUNNING,
            EngagementState.PAUSED,
            EngagementState.BLOCKED,
        )
        require_text(reason, "abort reason")
        return self._transition(EngagementState.ABORTED, now, completion_reason=reason)

    def _require_state(self, *states: EngagementState) -> None:
        if self.state not in states:
            expected = ", ".join(state.value for state in states)
            raise InvalidTransition(f"Engagement {self.id} must be in {expected}; current state is {self.state}")

    def _transition(
        self,
        state: EngagementState,
        now: datetime,
        *,
        completion_reason: str | None = None,
    ) -> Engagement:
        if state in {EngagementState.RUNNING, EngagementState.PAUSED}:
            completion_reason = None
        return self._change(now, state=state, completion_reason=completion_reason)

    def _change(self, now: datetime, **changes: object) -> Engagement:
        require_utc(now, "now")
        if now < self.updated_at:
            raise InvariantViolation("Engagement time cannot move backwards")
        return replace(self, **changes, version=self.version + 1, updated_at=now)  # type: ignore[arg-type]
