from __future__ import annotations

from dataclasses import replace
from datetime import datetime

from pydantic.dataclasses import dataclass

from .common import require_text, require_utc, utc_now
from .errors import InvariantViolation
from .ids import AssetId, BriefId, EngagementId, EvidenceId, ResearchTaskId, new_id


@dataclass(frozen=True, slots=True)
class AbuseCase:
    statement: str
    operation: str
    actor: str
    preconditions: tuple[str, ...]
    expected_impact: str
    priority: int
    evidence_ids: tuple[EvidenceId, ...] = ()
    status: str = "assumed"

    def __post_init__(self) -> None:
        for value in (self.statement, self.operation, self.actor, self.expected_impact):
            require_text(value, "abuse case field")
        if not 1 <= self.priority <= 100:
            raise InvariantViolation("Abuse case priority must be between 1 and 100")
        if self.status not in {"assumed", "observed", "confirmed", "third_party_claim"}:
            raise InvariantViolation("Unknown abuse case status")
        if self.status != "assumed" and not self.evidence_ids:
            raise InvariantViolation("Observed or confirmed abuse case requires evidence")


@dataclass(frozen=True, slots=True)
class ResearchTask:
    id: ResearchTaskId
    statement: str
    priority: int
    asset_ids: tuple[AssetId, ...]
    rationale: str
    status: str = "proposed"

    def __post_init__(self) -> None:
        require_text(self.statement, "research task statement")
        require_text(self.rationale, "research task rationale")
        if not 1 <= self.priority <= 100:
            raise InvariantViolation("Research task priority must be between 1 and 100")
        if not self.asset_ids:
            raise InvariantViolation("Research task requires assets")
        if self.status != "proposed":
            raise InvariantViolation("Analyst research tasks start as proposed")

    @classmethod
    def create(
        cls,
        statement: str,
        priority: int,
        asset_ids: tuple[AssetId, ...],
        rationale: str,
    ) -> ResearchTask:
        return cls(ResearchTaskId(new_id()), statement, priority, asset_ids, rationale)


@dataclass(frozen=True, slots=True)
class Unknown:
    question: str
    reason: str
    blocking: bool = False

    def __post_init__(self) -> None:
        require_text(self.question, "unknown question")
        require_text(self.reason, "unknown reason")


@dataclass(frozen=True, slots=True)
class BriefAnnotation:
    actor: str
    text: str
    created_at: datetime

    def __post_init__(self) -> None:
        require_text(self.actor, "annotation actor")
        require_text(self.text, "annotation text")
        require_utc(self.created_at, "annotation time")


@dataclass(frozen=True, slots=True)
class EngagementBrief:
    id: BriefId
    engagement_id: EngagementId
    business_summary: str
    critical_operations: tuple[str, ...]
    roles: tuple[str, ...]
    high_value_assets: tuple[AssetId, ...]
    abuse_cases: tuple[AbuseCase, ...]
    unknowns: tuple[Unknown, ...]
    research_queue: tuple[ResearchTask, ...]
    source_state_hash: str
    model_id: str
    created_at: datetime
    updated_at: datetime
    version: int = 1
    annotations: tuple[BriefAnnotation, ...] = ()

    def __post_init__(self) -> None:
        require_text(self.business_summary, "business summary")
        require_text(self.source_state_hash, "brief state hash")
        require_text(self.model_id, "brief model ID")
        require_utc(self.created_at, "brief creation time")
        require_utc(self.updated_at, "brief update time")
        if self.version < 1:
            raise InvariantViolation("Brief version must be positive")
        if len(set(self.high_value_assets)) != len(self.high_value_assets):
            raise InvariantViolation("Brief assets must be unique")

    @classmethod
    def create(
        cls,
        engagement_id: EngagementId,
        business_summary: str,
        critical_operations: tuple[str, ...],
        roles: tuple[str, ...],
        high_value_assets: tuple[AssetId, ...],
        abuse_cases: tuple[AbuseCase, ...],
        unknowns: tuple[Unknown, ...],
        research_queue: tuple[ResearchTask, ...],
        source_state_hash: str,
        model_id: str,
        *,
        created_at: datetime | None = None,
    ) -> EngagementBrief:
        now = created_at or utc_now()
        return cls(
            BriefId(new_id()),
            engagement_id,
            business_summary,
            critical_operations,
            roles,
            high_value_assets,
            abuse_cases,
            unknowns,
            research_queue,
            source_state_hash,
            model_id,
            now,
            now,
        )

    def refresh(
        self,
        business_summary: str,
        critical_operations: tuple[str, ...],
        roles: tuple[str, ...],
        high_value_assets: tuple[AssetId, ...],
        abuse_cases: tuple[AbuseCase, ...],
        unknowns: tuple[Unknown, ...],
        research_queue: tuple[ResearchTask, ...],
        source_state_hash: str,
        model_id: str,
        now: datetime,
    ) -> EngagementBrief:
        return self._change(
            now,
            business_summary=business_summary,
            critical_operations=critical_operations,
            roles=roles,
            high_value_assets=high_value_assets,
            abuse_cases=abuse_cases,
            unknowns=unknowns,
            research_queue=research_queue,
            source_state_hash=source_state_hash,
            model_id=model_id,
        )

    def annotate(self, actor: str, text: str, now: datetime) -> EngagementBrief:
        annotation = BriefAnnotation(actor, text, now)
        return self._change(now, annotations=(*self.annotations, annotation))

    def _change(self, now: datetime, **changes: object) -> EngagementBrief:
        require_utc(now, "brief update time")
        if now < self.updated_at:
            raise InvariantViolation("Brief time cannot move backwards")
        return replace(self, **changes, version=self.version + 1, updated_at=now)  # type: ignore[arg-type]
