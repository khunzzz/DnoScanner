from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from enum import StrEnum

from pydantic.dataclasses import dataclass

from .common import Fingerprint, normalize_text, require_text, require_utc, utc_now
from .errors import InvalidTransition, InvariantViolation
from .ids import AssetId, EngagementId, EvidenceId, HypothesisId, ObservationId, new_id


@dataclass(frozen=True, slots=True)
class NegativeResult:
    host: str
    path: str
    method: str
    role: str
    parameters: tuple[str, ...]
    evidence_id: EvidenceId
    observed_at: datetime

    def __post_init__(self) -> None:
        require_text(self.host, "negative result host")
        if not self.path.startswith("/"):
            raise InvariantViolation("Negative result path must be absolute")
        require_text(self.method, "negative result method")
        require_text(self.role, "negative result role")
        require_utc(self.observed_at, "negative result time")
        object.__setattr__(self, "method", self.method.upper())
        object.__setattr__(self, "parameters", tuple(sorted(set(self.parameters))))

    def covers(self, host: str, path: str, method: str, role: str, parameters: tuple[str, ...]) -> bool:
        return (
            self.host == host
            and self.path == path
            and self.method == method.upper()
            and self.role == role
            and set(parameters).issubset(self.parameters)
        )


class HypothesisState(StrEnum):
    OPEN = "open"
    CLOSED = "closed"


@dataclass(frozen=True, slots=True)
class Hypothesis:
    id: HypothesisId
    engagement_id: EngagementId
    statement: str
    asset_ids: tuple[AssetId, ...]
    role: str
    risk_area: str
    action_class: str
    preconditions: tuple[str, ...]
    minimal_experiment: str
    success_criteria: str
    falsification_criteria: str
    cost: int
    risk: int
    state: HypothesisState
    version: int
    created_at: datetime
    updated_at: datetime
    supporting_observation_ids: tuple[ObservationId, ...] = ()
    evidence_ids: tuple[EvidenceId, ...] = ()
    close_reason: str | None = None
    reopen_reason: str | None = None
    external_citations: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for value, name in (
            (self.statement, "statement"),
            (self.role, "role"),
            (self.risk_area, "risk area"),
            (self.action_class, "action class"),
            (self.minimal_experiment, "minimal experiment"),
            (self.success_criteria, "success criteria"),
            (self.falsification_criteria, "falsification criteria"),
        ):
            require_text(value, name)
        if not self.asset_ids or len(set(self.asset_ids)) != len(self.asset_ids):
            raise InvariantViolation("Hypothesis requires unique assets")
        if self.cost < 0 or not 0 <= self.risk <= 100:
            raise InvariantViolation("Hypothesis cost must be non-negative and risk must be between 0 and 100")
        if self.version < 1:
            raise InvariantViolation("Hypothesis version must be positive")
        require_utc(self.created_at, "hypothesis creation time")
        require_utc(self.updated_at, "hypothesis update time")

    @classmethod
    def create(
        cls,
        engagement_id: EngagementId,
        statement: str,
        asset_ids: tuple[AssetId, ...],
        role: str,
        risk_area: str,
        action_class: str,
        preconditions: tuple[str, ...],
        minimal_experiment: str,
        success_criteria: str,
        falsification_criteria: str,
        *,
        cost: int = 1,
        risk: int = 0,
        supporting_observation_ids: tuple[ObservationId, ...] = (),
        created_at: datetime | None = None,
    ) -> Hypothesis:
        now = created_at or utc_now()
        return cls(
            HypothesisId(new_id()),
            engagement_id,
            statement,
            asset_ids,
            role,
            risk_area,
            action_class,
            preconditions,
            minimal_experiment,
            success_criteria,
            falsification_criteria,
            cost,
            risk,
            HypothesisState.OPEN,
            1,
            now,
            now,
            supporting_observation_ids,
        )

    @property
    def dedup_key(self) -> Fingerprint:
        return Fingerprint.create(
            "dnoscanner.hypothesis.v1",
            {
                "engagement_id": self.engagement_id,
                "statement": normalize_text(self.statement),
                "asset_ids": sorted(str(asset_id) for asset_id in self.asset_ids),
                "role": normalize_text(self.role),
                "risk_area": normalize_text(self.risk_area),
                "action_class": normalize_text(self.action_class),
            },
        )

    def with_citations(self, citations: tuple[str, ...]) -> Hypothesis:
        if not citations or any(not item.strip() for item in citations):
            raise InvariantViolation("External hypothesis requires citations")
        return replace(self, external_citations=citations)

    def close(self, reason: str, now: datetime) -> Hypothesis:
        if self.state == HypothesisState.CLOSED:
            raise InvalidTransition("Hypothesis is already closed")
        require_text(reason, "close reason")
        return self._change(now, state=HypothesisState.CLOSED, close_reason=reason, reopen_reason=None)

    def reopen(self, reason: str, new_evidence_ids: tuple[EvidenceId, ...], now: datetime) -> Hypothesis:
        if self.state != HypothesisState.CLOSED:
            raise InvalidTransition("Only a closed hypothesis can be reopened")
        require_text(reason, "reopen reason")
        if not new_evidence_ids:
            raise InvariantViolation("Reopening requires new evidence")
        new_evidence = tuple(evidence_id for evidence_id in new_evidence_ids if evidence_id not in self.evidence_ids)
        if not new_evidence:
            raise InvariantViolation("Reopening requires evidence not already attached to the hypothesis")
        return self._change(
            now,
            state=HypothesisState.OPEN,
            evidence_ids=(*self.evidence_ids, *new_evidence),
            reopen_reason=reason,
            close_reason=None,
        )

    def _change(self, now: datetime, **changes: object) -> Hypothesis:
        require_utc(now, "now")
        if now < self.updated_at:
            raise InvariantViolation("Hypothesis time cannot move backwards")
        return replace(self, **changes, version=self.version + 1, updated_at=now)  # type: ignore[arg-type]
