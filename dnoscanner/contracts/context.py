from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from dnoscanner.domain.common import Fingerprint
from dnoscanner.domain.evidence import EvidenceRole
from dnoscanner.domain.ids import ArtifactId, EvidenceId, ObservationId


class ContextModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class AssetReference(ContextModel):
    id: str
    origin: str


class EvidenceReference(ContextModel):
    id: EvidenceId
    artifact_id: ArtifactId
    role: EvidenceRole
    source: str
    sha256: Fingerprint
    size: int = Field(ge=0)
    captured_at: datetime
    target_build: str
    session_version: str
    redaction_of: EvidenceId | None = None


class ObservationView(ContextModel):
    id: ObservationId
    source: str
    summary: str
    observed_at: datetime
    evidence_ids: tuple[EvidenceId, ...]
    occurrences: int = Field(1, ge=1)
    source_observation_ids: tuple[ObservationId, ...] = ()


class ActionCapability(ContextModel):
    kind: str
    description: str
    input_schema: dict[str, Any]
    binding: dict[str, str] = Field(default_factory=dict)
    side_effecting: bool = False


class RequestTemplateReference(ContextModel):
    id: str
    origin: str
    method: str
    path: str
    source_role: str
    side_effecting: bool


class ArtifactSlice(ContextModel):
    evidence_id: EvidenceId
    artifact_id: ArtifactId
    sha256: Fingerprint
    media_type: str
    text: str
    truncated: bool


class ContextSection(ContextModel):
    name: str
    content_json: str


class ContextOptimization(ContextModel):
    baseline_tokens: int = Field(ge=0)
    optimized_tokens: int = Field(ge=0)
    token_savings: int
    baseline_bytes: int = Field(ge=0)
    optimized_bytes: int = Field(ge=0)
    observations_before: int = Field(ge=0)
    observations_after: int = Field(ge=0)
    artifact_slices_before: int = Field(ge=0)
    artifact_slices_after: int = Field(ge=0)
    observation_reference_recall: float = Field(ge=0, le=1)
    evidence_reference_recall: float = Field(ge=0, le=1)
    artifact_content_recall: float = Field(ge=0, le=1)
    duration_us: int = Field(ge=0)


class LLMCallTelemetry(ContextModel):
    model_id: str
    state_hash: Fingerprint
    context_hash: Fingerprint
    compiler_version: str
    prompt_version: str
    section_bytes: tuple[tuple[str, int], ...] = ()
    input_tokens: int = Field(0, ge=0)
    output_tokens: int = Field(0, ge=0)
    cache_read_tokens: int = Field(0, ge=0)
    cache_write_tokens: int = Field(0, ge=0)
    cost_minor: int = Field(0, ge=0)
    duration_ms: int = Field(0, ge=0)
    validated_outcome: str
    failure_reason: str | None = None
    shadow: bool = False
