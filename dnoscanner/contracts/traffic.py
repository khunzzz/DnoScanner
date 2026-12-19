from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from dnoscanner.domain.common import Fingerprint
from dnoscanner.domain.engagement import Origin
from dnoscanner.domain.evidence import ArtifactRef
from dnoscanner.domain.ids import (
    ActionId,
    EngagementId,
    EvidenceId,
    ImportId,
    ObservationId,
    RequestTemplateId,
    SessionId,
    TrafficExchangeId,
)
from dnoscanner.domain.secrets import SecretRef


class TrafficModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class ValueSpec(TrafficModel):
    value: str | None = None
    secret_ref: SecretRef | None = None

    @model_validator(mode="after")
    def validate_source(self) -> ValueSpec:
        if (self.value is None) == (self.secret_ref is None):
            raise ValueError("Value must contain either redacted text or a secret reference")
        return self


class HeaderSpec(TrafficModel):
    name: str = Field(pattern=r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")
    value: ValueSpec


class QueryParam(TrafficModel):
    name: str
    value: ValueSpec


class BodyReplacement(TrafficModel):
    pointer: str
    secret_ref: SecretRef


class BodySpec(TrafficModel):
    artifact: ArtifactRef
    media_type: str
    replacements: tuple[BodyReplacement, ...] = ()


class RequestTemplate(TrafficModel):
    id: RequestTemplateId
    engagement_id: EngagementId
    origin: Origin
    method: str = Field(pattern=r"^[A-Z]+$")
    path: str
    query: tuple[QueryParam, ...] = ()
    headers: tuple[HeaderSpec, ...] = ()
    body: BodySpec | None = None
    source_evidence_id: EvidenceId
    source_role: str
    created_at: datetime

    @model_validator(mode="after")
    def validate_template(self) -> RequestTemplate:
        if not self.path.startswith("/") or self.path.startswith("//"):
            raise ValueError("Request path must be origin-relative")
        names = [header.name.lower() for header in self.headers]
        if len(set(names)) != len(names):
            raise ValueError("Request header names must be unique")
        forbidden = {"host", "content-length", "connection", "transfer-encoding", "upgrade"}
        if forbidden.intersection(names):
            raise ValueError("Request template contains a transport-controlled header")
        for ref in self.secret_references:
            if ref.engagement_id != self.engagement_id:
                raise ValueError("Template and secret must belong to the same engagement")
        if self.body is not None and self.body.artifact.engagement_id != self.engagement_id:
            raise ValueError("Template body must belong to the same engagement")
        if self.body is not None:
            for replacement in self.body.replacements:
                if replacement.secret_ref.engagement_id != self.engagement_id:
                    raise ValueError("Body secret must belong to the same engagement")
        return self

    @property
    def secret_references(self) -> tuple[SecretRef, ...]:
        values = [item.value for item in self.query] + [header.value for header in self.headers]
        refs = [value.secret_ref for value in values if value.secret_ref is not None]
        if self.body is not None:
            refs.extend(replacement.secret_ref for replacement in self.body.replacements)
        return tuple(refs)

    @property
    def side_effecting(self) -> bool:
        return self.method not in {"GET", "HEAD", "OPTIONS"}


class ReplayMode(StrEnum):
    BASELINE = "baseline"
    PROOF = "proof"
    VERIFICATION = "verification"
    NEGATIVE_CONTROL = "negative_control"


class ConnectionKind(StrEnum):
    DIRECT = "direct"
    PROXY = "proxy"


class EndpointEvidence(TrafficModel):
    host: str
    port: int = Field(ge=1, le=65535)
    family: int | None = None


class ConnectionProvenance(TrafficModel):
    resolved: EndpointEvidence
    connected: EndpointEvidence
    kind: ConnectionKind
    transformations: tuple[str, ...] = ()


class TrafficExchange(TrafficModel):
    id: TrafficExchangeId
    engagement_id: EngagementId
    action_id: ActionId | None
    request_template_id: RequestTemplateId
    origin: Origin
    method: str
    path: str
    query_hash: Fingerprint | None
    role: str
    session_id: SessionId | None
    session_version: str
    scope_version: int = Field(ge=1)
    replay_mode: ReplayMode
    status_code: int | None = Field(default=None, ge=100, le=599)
    duration_ms: int = Field(default=0, ge=0)
    evidence_ids: tuple[EvidenceId, ...]
    redirect_origin: Origin | None = None
    redirect_in_scope: bool | None = None
    recorded_at: datetime
    proxy_chain: tuple[str, ...] = ()
    connection: ConnectionProvenance | None = None

    @model_validator(mode="after")
    def validate_exchange(self) -> TrafficExchange:
        if len(set(self.evidence_ids)) != len(self.evidence_ids):
            raise ValueError("Traffic evidence must be unique")
        if not self.path.startswith("/"):
            raise ValueError("Traffic path must be origin-relative")
        return self


class HarImportReceipt(TrafficModel):
    id: ImportId
    engagement_id: EngagementId
    source_hash: Fingerprint
    raw_evidence_id: EvidenceId
    redacted_evidence_id: EvidenceId
    request_template_ids: tuple[RequestTemplateId, ...]
    observation_ids: tuple[ObservationId, ...]
    session_ids: tuple[SessionId, ...] = ()
    created_at: datetime


class HarImportResult(TrafficModel):
    receipt: HarImportReceipt
    entries: int = Field(ge=0)
    imported_entries: int = Field(ge=0)
    out_of_scope_entries: int = Field(ge=0)
    duplicate: bool


class EventPageItem(TrafficModel):
    sequence: int = Field(gt=0)
    event_id: UUID
