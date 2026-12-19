from __future__ import annotations

from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from dnoscanner.domain.evidence import EvidenceRole
from dnoscanner.domain.finding import EvidenceUse, Finding
from dnoscanner.domain.ids import AssetId, EngagementId, EvidenceId, GoalId


class FindingEvidenceInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    evidence_id: UUID
    role: EvidenceRole


class FindingSubmission(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    asset_ids: tuple[UUID, ...] = Field(min_length=1)
    goal_ids: tuple[UUID, ...] = ()
    root_cause: str = Field(min_length=1)
    vulnerability_class: str = Field(min_length=1)
    affected_component: str = Field(min_length=1)
    title: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    remediation: str = Field(min_length=1)
    demonstrated_impact: str = ""
    potential_impact: str = ""
    evidence: tuple[FindingEvidenceInput, ...] = ()

    def build(self, engagement_id: EngagementId) -> tuple[Finding, tuple[EvidenceUse, ...]]:
        finding = Finding.draft(
            engagement_id,
            tuple(AssetId(item) for item in self.asset_ids),
            self.root_cause,
            self.vulnerability_class,
            self.affected_component,
            self.title,
            self.summary,
            self.remediation,
            demonstrated_impact=self.demonstrated_impact,
            potential_impact=self.potential_impact,
            goal_ids=tuple(GoalId(item) for item in self.goal_ids),
        )
        evidence = tuple(EvidenceUse(EvidenceId(item.evidence_id), item.role) for item in self.evidence)
        return finding, evidence
