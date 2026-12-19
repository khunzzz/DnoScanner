from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

from dnoscanner.domain.common import Fingerprint
from dnoscanner.domain.evidence import EvidenceQuote, EvidenceRole
from dnoscanner.domain.finding import Finding
from dnoscanner.domain.ids import ArtifactId, EngagementId, EvidenceId, FindingId


class ReportFormat(StrEnum):
    JSON = "json"
    MD = "md"
    HTML = "html"
    ZIP = "zip"
    SARIF = "sarif"
    HAR = "har"


class EngagementReport(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: int = 1
    engagement_id: EngagementId
    engagement_name: str
    generated_at: datetime
    findings: tuple[Finding, ...]
    coverage_gaps: tuple[str, ...] = ()
    unknowns: tuple[str, ...] = ()


class EvidenceManifestEntry(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    evidence_id: EvidenceId
    artifact_id: ArtifactId
    path: str
    sha256: Fingerprint
    size: int = Field(ge=0)
    media_type: str
    role: EvidenceRole
    source: str
    source_action_id: str | None
    target_build: str
    session_version: str
    redaction_of: EvidenceId | None = None
    quote: EvidenceQuote | None = None


class EvidencePackageManifest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: int = 1
    engagement_id: EngagementId
    generated_at: datetime
    finding_ids: tuple[FindingId, ...]
    artifacts: tuple[EvidenceManifestEntry, ...]


class OfflineVerificationResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    valid: bool
    issues: tuple[str, ...] = ()
    artifact_count: int = 0
