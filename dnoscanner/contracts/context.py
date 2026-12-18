from __future__ import annotations

from datetime import datetime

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
    shadow: bool = False
