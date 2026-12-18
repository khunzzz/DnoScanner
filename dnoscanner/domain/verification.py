from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from enum import StrEnum

from pydantic.dataclasses import dataclass

from .common import require_text, require_utc, utc_now
from .errors import InvalidTransition, InvariantViolation
from .evidence import EvidenceRole
from .ids import EngagementId, EvidenceId, FindingId, VerificationId, new_id


@dataclass(frozen=True, slots=True)
class VerificationProfile:
    id: str
    version: int
    required_roles: tuple[EvidenceRole, ...] = (
        EvidenceRole.BASELINE,
        EvidenceRole.PROOF,
        EvidenceRole.VERIFICATION,
        EvidenceRole.NEGATIVE_CONTROL,
    )
    minimum_verifications: int = 1

    def __post_init__(self) -> None:
        require_text(self.id, "verification profile ID")
        if self.version < 1 or self.minimum_verifications < 1:
            raise InvariantViolation("Verification profile version and reproduction count must be positive")
        if len(set(self.required_roles)) != len(self.required_roles):
            raise InvariantViolation("Verification profile roles must be unique")
        if EvidenceRole.PROOF not in self.required_roles or EvidenceRole.VERIFICATION not in self.required_roles:
            raise InvariantViolation("Verification profile requires proof and independent verification")


@dataclass(frozen=True, slots=True)
class ValidationIssue:
    code: str
    message: str
    evidence_id: EvidenceId | None = None

    def __post_init__(self) -> None:
        require_text(self.code, "validation issue code")
        require_text(self.message, "validation issue message")


@dataclass(frozen=True, slots=True)
class ValidationReport:
    issues: tuple[ValidationIssue, ...] = ()

    @property
    def valid(self) -> bool:
        return not self.issues

    @property
    def reasons(self) -> tuple[str, ...]:
        return tuple(f"{issue.code}: {issue.message}" for issue in self.issues)


class RunState(StrEnum):
    RUNNING = "running"
    CONFIRMED = "confirmed"
    REJECTED = "rejected"
    INCONCLUSIVE = "inconclusive"


@dataclass(frozen=True, slots=True)
class VerificationRun:
    id: VerificationId
    engagement_id: EngagementId
    finding_id: FindingId
    parent_run_id: VerificationId | None
    target_build: str
    state: RunState
    version: int
    created_at: datetime
    updated_at: datetime
    notes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        require_text(self.target_build, "verification target build")
        if self.version < 1:
            raise InvariantViolation("Verification run version must be positive")
        require_utc(self.created_at, "verification creation time")
        require_utc(self.updated_at, "verification update time")
        if self.updated_at < self.created_at:
            raise InvariantViolation("Verification update cannot precede creation")

    @classmethod
    def start(
        cls,
        engagement_id: EngagementId,
        finding_id: FindingId,
        target_build: str,
        *,
        parent_run_id: VerificationId | None = None,
        created_at: datetime | None = None,
    ) -> VerificationRun:
        now = created_at or utc_now()
        return cls(
            VerificationId(new_id()),
            engagement_id,
            finding_id,
            parent_run_id,
            target_build,
            RunState.RUNNING,
            1,
            now,
            now,
        )

    def complete(self, state: RunState, notes: tuple[str, ...], now: datetime) -> VerificationRun:
        if self.state != RunState.RUNNING:
            raise InvalidTransition("Verification run is already completed")
        if state == RunState.RUNNING:
            raise InvalidTransition("Verification completion requires a terminal state")
        if state == RunState.CONFIRMED and not notes:
            raise InvariantViolation("Confirmation requires verification notes")
        require_utc(now, "now")
        if now < self.updated_at:
            raise InvariantViolation("Verification time cannot move backwards")
        return replace(self, state=state, notes=notes, version=self.version + 1, updated_at=now)
