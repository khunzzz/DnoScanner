from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, SecretStr

from dnoscanner.domain.common import Fingerprint
from dnoscanner.domain.evidence import ArtifactRef
from dnoscanner.domain.ids import EngagementId, EvidenceId, ImportId, ObservationId, RequestTemplateId
from dnoscanner.domain.secrets import SecretRef


class WebModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class OperationKind(StrEnum):
    HTTP = "http"
    WEBSOCKET = "websocket"
    SSE = "sse"
    GRAPHQL = "graphql"


class WebOperation(WebModel):
    method: str
    url: str
    kind: OperationKind
    line: int = Field(ge=1)
    source: str
    operation_name: str | None = None


class RouteFact(WebModel):
    path: str
    line: int = Field(ge=1)


class FeatureFlagFact(WebModel):
    name: str
    line: int = Field(ge=1)


class DomSinkFact(WebModel):
    kind: str
    line: int = Field(ge=1)


class LibraryFact(WebModel):
    name: str
    version: str | None = None
    line: int = Field(ge=1)


class SecretCandidate(WebModel):
    name: str
    value: SecretStr
    fingerprint: Fingerprint
    line: int = Field(ge=1)


class SecretCandidateMetadata(WebModel):
    name: str
    fingerprint: Fingerprint
    line: int = Field(ge=1)
    secret_ref: SecretRef


class JavaScriptAnalysis(WebModel):
    operations: tuple[WebOperation, ...] = ()
    routes: tuple[RouteFact, ...] = ()
    feature_flags: tuple[FeatureFlagFact, ...] = ()
    auth_flows: tuple[WebOperation, ...] = ()
    trust_boundaries: tuple[str, ...] = ()
    dom_sinks: tuple[DomSinkFact, ...] = ()
    libraries: tuple[LibraryFact, ...] = ()
    secret_candidates: tuple[SecretCandidate, ...] = ()
    parse_errors: tuple[int, ...] = ()


class SourceMapSource(WebModel):
    name: str
    content: str | None = None


class SourceMapDocument(WebModel):
    version: int
    sources: tuple[SourceMapSource, ...]
    names: tuple[str, ...] = ()


class ReconstructedSource(WebModel):
    name: str
    artifact: ArtifactRef


class WebSurfaceResult(WebModel):
    import_id: ImportId
    source_evidence_id: EvidenceId
    report_evidence_id: EvidenceId
    request_template_ids: tuple[RequestTemplateId, ...]
    observation_id: ObservationId
    operation_count: int = Field(ge=0)
    out_of_scope_count: int = Field(ge=0)
    secret_candidates: tuple[SecretCandidateMetadata, ...] = ()
    reconstructed_sources: tuple[ReconstructedSource, ...] = ()
    duplicate: bool = False


class WebImportReceipt(WebModel):
    id: ImportId
    engagement_id: EngagementId
    source_hash: Fingerprint
    source_url: str
    role: str
    result: WebSurfaceResult
    created_at: datetime
