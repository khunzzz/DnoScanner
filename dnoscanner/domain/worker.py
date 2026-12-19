from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum

from .common import require_text, require_utc
from .errors import InvalidTransition, InvariantViolation
from .ids import WorkerId, WorkspaceId, new_id


class WorkerStatus(StrEnum):
    ONLINE = "online"
    DRAINING = "draining"
    OFFLINE = "offline"


@dataclass(frozen=True, slots=True)
class WorkerRegistration:
    id: WorkerId
    name: str
    workspaces: tuple[WorkspaceId, ...]
    capabilities: tuple[str, ...]
    task_queues: tuple[str, ...]
    status: WorkerStatus
    enrolled_at: datetime
    last_heartbeat: datetime
    version: int = 1

    def __post_init__(self) -> None:
        require_text(self.name, "worker name")
        if not self.workspaces or not self.capabilities or not self.task_queues:
            raise InvariantViolation("Worker requires workspaces, capabilities, and task queues")
        for values, name in (
            (self.workspaces, "workspaces"),
            (self.capabilities, "capabilities"),
            (self.task_queues, "task queues"),
        ):
            if len(set(values)) != len(values):
                raise InvariantViolation(f"Worker {name} must be unique")
        if self.version < 1:
            raise InvariantViolation("Worker version must be positive")
        require_utc(self.enrolled_at, "worker enrollment")
        require_utc(self.last_heartbeat, "worker heartbeat")
        if self.last_heartbeat < self.enrolled_at:
            raise InvariantViolation("Worker heartbeat cannot precede enrollment")

    @classmethod
    def enroll(
        cls,
        name: str,
        workspaces: tuple[WorkspaceId, ...],
        capabilities: tuple[str, ...],
        now: datetime,
    ) -> WorkerRegistration:
        normalized = tuple(sorted(set(capabilities)))
        queues = tuple(f"dnoscanner-{capability}" for capability in normalized)
        return cls(WorkerId(new_id()), name, workspaces, normalized, queues, WorkerStatus.ONLINE, now, now)

    def heartbeat(self, now: datetime) -> WorkerRegistration:
        require_utc(now, "worker heartbeat")
        if self.status != WorkerStatus.ONLINE:
            raise InvalidTransition("Only an online worker can heartbeat")
        if now < self.last_heartbeat:
            raise InvariantViolation("Worker heartbeat cannot move backwards")
        return replace(self, last_heartbeat=now, version=self.version + 1)

    def drain(self) -> WorkerRegistration:
        if self.status != WorkerStatus.ONLINE:
            raise InvalidTransition("Only an online worker can drain")
        return replace(self, status=WorkerStatus.DRAINING, version=self.version + 1)

    def mark_offline(self) -> WorkerRegistration:
        if self.status == WorkerStatus.OFFLINE:
            raise InvalidTransition("Worker is already offline")
        return replace(self, status=WorkerStatus.OFFLINE, version=self.version + 1)
