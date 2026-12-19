from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum

from .common import require_utc, utc_now
from .errors import InvalidTransition, InvariantViolation
from .ids import EngagementId, EvidenceId, OOBInteractionId, new_id


class OOBKind(StrEnum):
    HTTP = "http"
    DNS = "dns"
    EMAIL = "email"


class OOBStatus(StrEnum):
    PENDING = "pending"
    RECEIVED = "received"


@dataclass(frozen=True, slots=True)
class OOBInteraction:
    id: OOBInteractionId
    engagement_id: EngagementId
    kind: OOBKind
    status: OOBStatus
    created_at: datetime
    expires_at: datetime
    evidence_id: EvidenceId | None = None
    received_at: datetime | None = None
    scope_version: int = 1
    source: str = ""
    version: int = 1

    def __post_init__(self) -> None:
        require_utc(self.created_at, "OOB creation")
        require_utc(self.expires_at, "OOB expiry")
        if self.expires_at <= self.created_at:
            raise InvariantViolation("OOB expiry must follow creation")
        if self.received_at is not None:
            require_utc(self.received_at, "OOB receipt")
        if self.version < 1 or self.scope_version < 1:
            raise InvariantViolation("OOB versions must be positive")
        if self.status == OOBStatus.PENDING and self.evidence_id is not None:
            raise InvariantViolation("Pending OOB interaction cannot contain evidence")
        if self.status == OOBStatus.RECEIVED and (self.evidence_id is None or self.received_at is None):
            raise InvariantViolation("Received OOB interaction requires evidence and receipt time")

    @classmethod
    def pending(
        cls,
        engagement_id: EngagementId,
        kind: OOBKind,
        *,
        expires_at: datetime,
        created_at: datetime | None = None,
    ) -> OOBInteraction:
        now = created_at or utc_now()
        return cls(OOBInteractionId(new_id()), engagement_id, OOBKind(kind), OOBStatus.PENDING, now, expires_at)

    def receive(self, evidence_id: EvidenceId, now: datetime, source: str) -> OOBInteraction:
        if self.status != OOBStatus.PENDING:
            raise InvalidTransition("OOB interaction is already completed")
        if now > self.expires_at:
            raise InvalidTransition("OOB interaction has expired")
        if not source.strip():
            raise InvariantViolation("OOB source must not be empty")
        return replace(
            self,
            status=OOBStatus.RECEIVED,
            evidence_id=evidence_id,
            received_at=now,
            source=source,
            version=self.version + 1,
        )
