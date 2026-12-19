from __future__ import annotations

from datetime import datetime

from pydantic.dataclasses import dataclass

from .common import require_text, require_utc
from .errors import InvariantViolation
from .ids import EngagementId, EvidenceId, SourceSnapshotId, new_id


@dataclass(frozen=True, slots=True)
class SourceSnapshot:
    id: SourceSnapshotId
    engagement_id: EngagementId
    source_uri: str
    evidence_id: EvidenceId
    file_count: int
    content_hash: str
    created_at: datetime
    version: int = 1

    def __post_init__(self) -> None:
        require_text(self.source_uri, "source URI")
        require_utc(self.created_at, "source snapshot creation")
        if self.file_count < 1 or self.version != 1:
            raise InvariantViolation("Source snapshot requires files and immutable version 1")
        if len(self.content_hash) != 64:
            raise InvariantViolation("Source snapshot requires SHA-256")

    @classmethod
    def create(
        cls,
        engagement_id: EngagementId,
        source_uri: str,
        evidence_id: EvidenceId,
        file_count: int,
        content_hash: str,
        now: datetime,
        snapshot_id: SourceSnapshotId | None = None,
    ) -> SourceSnapshot:
        return cls(
            snapshot_id or SourceSnapshotId(new_id()),
            engagement_id,
            source_uri,
            evidence_id,
            file_count,
            content_hash,
            now,
        )
