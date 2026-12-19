from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from enum import StrEnum

from pydantic.dataclasses import dataclass

from .common import Fingerprint, deterministic_id, require_text, require_utc, utc_now
from .errors import InvariantViolation
from .ids import ArtifactId, CleanupId, EngagementId


class CleanupState(StrEnum):
    PLANNED = "planned"
    DELETED = "deleted"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class CleanupRecord:
    id: CleanupId
    engagement_id: EngagementId | None
    artifact_id: ArtifactId
    content_hash: Fingerprint
    artifact_role: str
    state: CleanupState
    created_at: datetime
    updated_at: datetime
    version: int = 1
    failure: str | None = None

    def __post_init__(self) -> None:
        require_text(self.artifact_role, "cleanup artifact role")
        require_utc(self.created_at, "cleanup creation")
        require_utc(self.updated_at, "cleanup update")
        if self.updated_at < self.created_at or self.version < 1:
            raise InvariantViolation("Cleanup time/version is invalid")

    @classmethod
    def plan(
        cls,
        engagement_id: EngagementId | None,
        artifact_id: ArtifactId,
        content_hash: Fingerprint,
        artifact_role: str,
        now: datetime | None = None,
    ) -> CleanupRecord:
        created = now or utc_now()
        return cls(
            CleanupId(deterministic_id("dnoscanner.cleanup.v1", str(artifact_id))),
            engagement_id,
            artifact_id,
            content_hash,
            artifact_role,
            CleanupState.PLANNED,
            created,
            created,
        )

    def deleted(self, now: datetime) -> CleanupRecord:
        return self._change(CleanupState.DELETED, now, failure=None)

    def failed(self, reason: str, now: datetime) -> CleanupRecord:
        require_text(reason, "cleanup failure")
        return self._change(CleanupState.FAILED, now, failure=reason)

    def _change(self, state: CleanupState, now: datetime, **changes: object) -> CleanupRecord:
        if now < self.updated_at:
            raise InvariantViolation("Cleanup time cannot move backwards")
        return replace(self, state=state, updated_at=now, version=self.version + 1, **changes)  # type: ignore[arg-type]
