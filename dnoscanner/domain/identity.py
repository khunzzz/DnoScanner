from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from enum import StrEnum

from pydantic.dataclasses import dataclass

from .common import require_text, require_utc, utc_now
from .errors import InvalidTransition, InvariantViolation
from .ids import EngagementId, IdentityId, new_id
from .secrets import SecretRef


class IdentityStatus(StrEnum):
    CREATED = "created"
    REGISTERED = "registered"
    BLOCKED = "blocked"
    CLEANED = "cleaned"


@dataclass(frozen=True, slots=True)
class TestIdentity:
    id: IdentityId
    engagement_id: EngagementId
    role: str
    email: str
    mailbox_id: str
    password_ref: SecretRef
    status: IdentityStatus
    cleanup_required: bool
    created_at: datetime
    updated_at: datetime
    version: int = 1

    def __post_init__(self) -> None:
        require_text(self.role, "identity role")
        require_text(self.email, "identity email")
        require_text(self.mailbox_id, "identity mailbox")
        require_utc(self.created_at, "identity creation time")
        require_utc(self.updated_at, "identity update time")
        if self.version < 1:
            raise InvariantViolation("Identity version must be positive")
        if self.password_ref.engagement_id != self.engagement_id:
            raise InvariantViolation("Identity and password belong to different engagements")

    @classmethod
    def create(
        cls,
        engagement_id: EngagementId,
        role: str,
        email: str,
        mailbox_id: str,
        password_ref: SecretRef,
        *,
        created_at: datetime | None = None,
    ) -> TestIdentity:
        now = created_at or utc_now()
        return cls(
            IdentityId(new_id()),
            engagement_id,
            role,
            email,
            mailbox_id,
            password_ref,
            IdentityStatus.CREATED,
            True,
            now,
            now,
        )

    def mark_registered(self, now: datetime) -> TestIdentity:
        if self.status != IdentityStatus.CREATED:
            raise InvalidTransition("Only created identity can become registered")
        return self._change(now, status=IdentityStatus.REGISTERED)

    def mark_blocked(self, now: datetime) -> TestIdentity:
        if self.status == IdentityStatus.CLEANED:
            raise InvalidTransition("Cleaned identity cannot be blocked")
        return self._change(now, status=IdentityStatus.BLOCKED)

    def mark_cleaned(self, now: datetime) -> TestIdentity:
        if not self.cleanup_required:
            raise InvalidTransition("Identity does not require cleanup")
        return self._change(now, status=IdentityStatus.CLEANED, cleanup_required=False)

    def _change(self, now: datetime, **changes: object) -> TestIdentity:
        require_utc(now, "identity update time")
        if now < self.updated_at:
            raise InvariantViolation("Identity time cannot move backwards")
        return replace(self, **changes, version=self.version + 1, updated_at=now)  # type: ignore[arg-type]
