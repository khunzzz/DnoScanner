from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from enum import StrEnum

from pydantic.dataclasses import dataclass

from .common import Fingerprint, require_text, require_utc, utc_now
from .errors import InvalidTransition, InvariantViolation
from .evidence import EvidenceRole
from .ids import AssetId, EngagementId, EvidenceId, FindingId, GoalId, new_id


class FindingLifecycle(StrEnum):
    DRAFT = "draft"
    CANDIDATE = "candidate"
    VALIDATING = "validating"
    COMPLETED = "completed"


class VerificationState(StrEnum):
    UNVERIFIED = "unverified"
    CONFIRMED = "confirmed"
    REJECTED = "rejected"
    INCONCLUSIVE = "inconclusive"


class HandlingState(StrEnum):
    OPEN = "open"
    FIXED = "fixed"
    REOPENED = "reopened"
    RISK_ACCEPTED = "risk_accepted"
    DUPLICATE = "duplicate"


@dataclass(frozen=True, slots=True)
class EvidenceUse:
    evidence_id: EvidenceId
    role: EvidenceRole

    def __post_init__(self) -> None:
        if self.role == EvidenceRole.CONTEXT:
            raise InvariantViolation("Finding evidence must have a specific proof role")


@dataclass(frozen=True, slots=True)
class Finding:
    id: FindingId
    engagement_id: EngagementId
    asset_ids: tuple[AssetId, ...]
    root_cause_fingerprint: Fingerprint
    vulnerability_class: str
    affected_component: str
    title: str
    summary: str
    remediation: str
    demonstrated_impact: str
    potential_impact: str
    lifecycle: FindingLifecycle
    verification: VerificationState
    handling: HandlingState
    evidence: tuple[EvidenceUse, ...]
    version: int
    created_at: datetime
    updated_at: datetime
    verification_notes: tuple[str, ...] = ()
    prerequisites: tuple[str, ...] = ()
    reproduction_steps: tuple[str, ...] = ()
    expected_result: str = ""
    actual_result: str = ""
    cvss_version: str | None = None
    cvss_vector: str | None = None
    cvss_score: float | None = None
    cvss_severity: str | None = None
    cvss_rationale: str = ""
    business_risk: str = "unknown"
    goal_ids: tuple[GoalId, ...] = ()

    def __post_init__(self) -> None:
        for value, name in (
            (self.vulnerability_class, "vulnerability class"),
            (self.affected_component, "affected component"),
            (self.title, "finding title"),
            (self.summary, "finding summary"),
            (self.remediation, "finding remediation"),
        ):
            require_text(value, name)
        if not self.asset_ids or len(set(self.asset_ids)) != len(self.asset_ids):
            raise InvariantViolation("Finding requires unique assets")
        if len({item.evidence_id for item in self.evidence}) != len(self.evidence):
            raise InvariantViolation("Finding evidence must be unique")
        if len(set(self.goal_ids)) != len(self.goal_ids):
            raise InvariantViolation("Finding goals must be unique")
        if self.version < 1:
            raise InvariantViolation("Finding version must be positive")
        require_utc(self.created_at, "finding creation time")
        require_utc(self.updated_at, "finding update time")
        if self.verification == VerificationState.CONFIRMED:
            roles = {item.role for item in self.evidence}
            if not {EvidenceRole.PROOF, EvidenceRole.VERIFICATION}.issubset(roles):
                raise InvariantViolation("Confirmed finding requires proof and verification evidence")
        if self.lifecycle != FindingLifecycle.COMPLETED and self.verification in {
            VerificationState.CONFIRMED,
            VerificationState.REJECTED,
            VerificationState.INCONCLUSIVE,
        }:
            raise InvariantViolation("Technical verification result requires completed lifecycle")

    @classmethod
    def draft(
        cls,
        engagement_id: EngagementId,
        asset_ids: tuple[AssetId, ...],
        root_cause: str,
        vulnerability_class: str,
        affected_component: str,
        title: str,
        summary: str,
        remediation: str,
        *,
        demonstrated_impact: str = "",
        potential_impact: str = "",
        goal_ids: tuple[GoalId, ...] = (),
        created_at: datetime | None = None,
    ) -> Finding:
        now = created_at or utc_now()
        fingerprint = Fingerprint.create(
            "dnoscanner.finding.root-cause.v1",
            {
                "engagement_id": engagement_id,
                "asset_ids": sorted(str(asset_id) for asset_id in asset_ids),
                "root_cause": root_cause,
                "vulnerability_class": vulnerability_class,
            },
        )
        return cls(
            FindingId(new_id()),
            engagement_id,
            asset_ids,
            fingerprint,
            vulnerability_class,
            affected_component,
            title,
            summary,
            remediation,
            demonstrated_impact,
            potential_impact,
            FindingLifecycle.DRAFT,
            VerificationState.UNVERIFIED,
            HandlingState.OPEN,
            (),
            1,
            now,
            now,
            goal_ids=goal_ids,
        )

    def set_severity(
        self,
        version: str,
        vector: str,
        score: float,
        severity: str,
        rationale: str,
        business_risk: str,
        now: datetime,
    ) -> Finding:
        require_text(rationale, "CVSS rationale")
        require_text(business_risk, "business risk")
        if version not in {"3.1", "4.0"}:
            raise InvariantViolation("Supported CVSS versions are 3.1 and 4.0")
        if not vector.startswith(f"CVSS:{version}/"):
            raise InvariantViolation("CVSS vector version does not match")
        if not 0 <= score <= 10:
            raise InvariantViolation("CVSS score must be between 0 and 10")
        return self._change(
            now,
            cvss_version=version,
            cvss_vector=vector,
            cvss_score=score,
            cvss_severity=severity,
            cvss_rationale=rationale,
            business_risk=business_risk,
        )

    def submit(self, evidence: tuple[EvidenceUse, ...], now: datetime) -> Finding:
        self._require_lifecycle(FindingLifecycle.DRAFT)
        return self._change(now, lifecycle=FindingLifecycle.CANDIDATE, evidence=evidence)

    def start_validation(self, now: datetime) -> Finding:
        self._require_lifecycle(FindingLifecycle.CANDIDATE)
        return self._change(now, lifecycle=FindingLifecycle.VALIDATING)

    def confirm(self, evidence: tuple[EvidenceUse, ...], notes: str, now: datetime) -> Finding:
        self._require_lifecycle(FindingLifecycle.VALIDATING)
        require_text(notes, "verification notes")
        roles = {item.role for item in evidence}
        if not {EvidenceRole.PROOF, EvidenceRole.VERIFICATION}.issubset(roles):
            raise InvariantViolation("Confirmation requires proof and verification evidence")
        return self._change(
            now,
            lifecycle=FindingLifecycle.COMPLETED,
            verification=VerificationState.CONFIRMED,
            evidence=evidence,
            verification_notes=(*self.verification_notes, notes),
        )

    def reject(self, reason: str, now: datetime) -> Finding:
        self._require_lifecycle(FindingLifecycle.VALIDATING)
        require_text(reason, "rejection reason")
        return self._complete_verification(VerificationState.REJECTED, reason, now)

    def inconclusive(self, reason: str, now: datetime) -> Finding:
        self._require_lifecycle(FindingLifecycle.VALIDATING)
        require_text(reason, "inconclusive reason")
        return self._complete_verification(VerificationState.INCONCLUSIVE, reason, now)

    def mark_fixed(self, now: datetime) -> Finding:
        if self.verification != VerificationState.CONFIRMED:
            raise InvalidTransition("Only a confirmed finding can be marked fixed")
        if self.handling not in {HandlingState.OPEN, HandlingState.REOPENED}:
            raise InvalidTransition("Finding is not open")
        return self._change(now, handling=HandlingState.FIXED)

    def accept_risk(self, reason: str, now: datetime) -> Finding:
        self._require_lifecycle(FindingLifecycle.COMPLETED)
        require_text(reason, "risk acceptance reason")
        return self._change(
            now,
            handling=HandlingState.RISK_ACCEPTED,
            verification_notes=(*self.verification_notes, reason),
        )

    def request_retest(self, reason: str, now: datetime) -> Finding:
        self._require_lifecycle(FindingLifecycle.COMPLETED)
        require_text(reason, "retest reason")
        return self._change(
            now,
            lifecycle=FindingLifecycle.VALIDATING,
            verification=VerificationState.UNVERIFIED,
            handling=HandlingState.REOPENED,
            verification_notes=(*self.verification_notes, reason),
        )

    def mark_duplicate(self, reason: str, now: datetime) -> Finding:
        require_text(reason, "duplicate reason")
        return self._change(
            now,
            lifecycle=FindingLifecycle.COMPLETED,
            handling=HandlingState.DUPLICATE,
            verification_notes=(*self.verification_notes, reason),
        )

    def _complete_verification(self, state: VerificationState, reason: str, now: datetime) -> Finding:
        return self._change(
            now,
            lifecycle=FindingLifecycle.COMPLETED,
            verification=state,
            verification_notes=(*self.verification_notes, reason),
        )

    def _require_lifecycle(self, *states: FindingLifecycle) -> None:
        if self.lifecycle not in states:
            expected = ", ".join(state.value for state in states)
            raise InvalidTransition(f"Finding {self.id} must be in {expected}; current state is {self.lifecycle}")

    def _change(self, now: datetime, **changes: object) -> Finding:
        require_utc(now, "now")
        if now < self.updated_at:
            raise InvariantViolation("Finding time cannot move backwards")
        return replace(self, **changes, version=self.version + 1, updated_at=now)  # type: ignore[arg-type]
