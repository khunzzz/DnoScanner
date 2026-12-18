from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from enum import StrEnum

from pydantic.dataclasses import dataclass

from .common import require_text, require_utc
from .errors import InvalidTransition, InvariantViolation
from .ids import AssetId, CoverageId, EngagementId, EvidenceId, new_id


@dataclass(frozen=True, slots=True)
class WebCoverageCell:
    asset_id: AssetId
    endpoint: str
    method: str
    role: str
    risk_area: str

    def __post_init__(self) -> None:
        if not self.endpoint.startswith("/"):
            raise InvariantViolation("Coverage endpoint must be an absolute path")
        require_text(self.method, "coverage method")
        require_text(self.role, "coverage role")
        require_text(self.risk_area, "coverage risk area")
        object.__setattr__(self, "method", self.method.upper())


@dataclass(frozen=True, slots=True)
class WorkflowCoverageCell:
    workflow: str
    transition: str
    role: str
    invariant: str

    def __post_init__(self) -> None:
        require_text(self.workflow, "coverage workflow")
        require_text(self.transition, "coverage transition")
        require_text(self.role, "coverage role")
        require_text(self.invariant, "coverage invariant")


CoverageCell = WebCoverageCell | WorkflowCoverageCell


@dataclass(frozen=True, slots=True)
class ObservationBounds:
    observed_from: datetime
    observed_to: datetime

    def __post_init__(self) -> None:
        require_utc(self.observed_from, "observation lower bound")
        require_utc(self.observed_to, "observation upper bound")
        if self.observed_to < self.observed_from:
            raise InvariantViolation("Observation bounds cannot be reversed")


class CoverageState(StrEnum):
    UNEXPLORED = "unexplored"
    COVERED = "covered"
    BLOCKED = "blocked"
    NOT_APPLICABLE = "not_applicable"


@dataclass(frozen=True, slots=True)
class CoverageRecord:
    id: CoverageId
    engagement_id: EngagementId
    cell: CoverageCell
    state: CoverageState
    evidence_ids: tuple[EvidenceId, ...] = ()
    bounds: ObservationBounds | None = None
    required: bool = True
    reason: str | None = None
    version: int = 1

    def __post_init__(self) -> None:
        if self.version < 1:
            raise InvariantViolation("Coverage version must be positive")
        if len(set(self.evidence_ids)) != len(self.evidence_ids):
            raise InvariantViolation("Coverage evidence must be unique")
        if self.state == CoverageState.COVERED and (not self.evidence_ids or self.bounds is None):
            raise InvariantViolation("Covered cell requires evidence and observation bounds")
        if self.state == CoverageState.BLOCKED:
            require_text(self.reason or "", "coverage block reason")

    @classmethod
    def unexplored(cls, engagement_id: EngagementId, cell: CoverageCell) -> CoverageRecord:
        return cls(CoverageId(new_id()), engagement_id, cell, CoverageState.UNEXPLORED)

    def cover(
        self,
        evidence_ids: tuple[EvidenceId, ...],
        bounds: ObservationBounds,
    ) -> CoverageRecord:
        if self.state == CoverageState.NOT_APPLICABLE:
            raise InvalidTransition("Not-applicable coverage cannot become covered")
        if not evidence_ids:
            raise InvariantViolation("Coverage requires evidence")
        return replace(
            self,
            state=CoverageState.COVERED,
            evidence_ids=evidence_ids,
            bounds=bounds,
            reason=None,
            version=self.version + 1,
        )

    def block(self, reason: str) -> CoverageRecord:
        require_text(reason, "coverage block reason")
        return replace(
            self,
            state=CoverageState.BLOCKED,
            evidence_ids=(),
            bounds=None,
            reason=reason,
            version=self.version + 1,
        )

    def mark_not_applicable(self, reason: str) -> CoverageRecord:
        require_text(reason, "coverage exclusion reason")
        return replace(
            self,
            state=CoverageState.NOT_APPLICABLE,
            evidence_ids=(),
            bounds=None,
            reason=reason,
            version=self.version + 1,
        )
