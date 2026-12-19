from __future__ import annotations

from enum import StrEnum
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field

from dnoscanner.contracts.context import (
    ArtifactSlice,
    AssetReference,
    ContextSection,
    EvidenceReference,
    LLMCallTelemetry,
    ObservationView,
)
from dnoscanner.domain.brief import ResearchTask
from dnoscanner.domain.common import Fingerprint
from dnoscanner.domain.coverage import CoverageRecord
from dnoscanner.domain.engagement import Goal
from dnoscanner.domain.execution import Intent
from dnoscanner.domain.hypothesis import Hypothesis, NegativeResult
from dnoscanner.domain.ids import EngagementId


class PlanningContext(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    engagement_id: EngagementId
    state_hash: Fingerprint
    goals: tuple[Goal, ...]
    coverage: tuple[CoverageRecord, ...]
    hypotheses: tuple[Hypothesis, ...]
    active_intents: tuple[Intent, ...]
    negative_history: tuple[NegativeResult, ...] = ()
    pivot_reasons: tuple[str, ...] = ()
    strategy: str = "default"
    token_budget: int = Field(20_000, ge=1)
    operator_constraints: tuple[str, ...] = ()
    assets: tuple[AssetReference, ...] = ()
    research_queue: tuple[ResearchTask, ...] = ()
    evidence: tuple[EvidenceReference, ...] = ()
    observations: tuple[ObservationView, ...] = ()
    artifact_slices: tuple[ArtifactSlice, ...] = ()
    sections: tuple[ContextSection, ...] = ()
    compiler_version: str = "context-v3"
    prompt_version: str = "planner-v1"
    context_hash: Fingerprint | None = None
    token_estimate: int = Field(0, ge=0)

    def render_prompt(self) -> str:
        return "\n\n".join(f"## {section.name}\n{section.content_json}" for section in self.sections)


class PlannerFailureKind(StrEnum):
    UNAVAILABLE = "unavailable"
    TIMEOUT = "timeout"
    SCHEMA_INVALID = "schema_invalid"
    EMPTY = "empty"
    POLICY_REJECTED = "policy_rejected"


class PlannerProposal(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    hypotheses: tuple[Hypothesis, ...] = ()
    intents: tuple[Intent, ...] = ()
    completion_requested: bool = False
    model_id: str = "unknown"
    telemetry: LLMCallTelemetry | None = None
    failure: PlannerFailureKind | None = None


class AgentRuntime(Protocol):
    async def plan(self, context: PlanningContext) -> PlannerProposal: ...
