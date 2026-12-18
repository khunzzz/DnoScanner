from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from pydantic.dataclasses import dataclass

from .common import Fingerprint, require_text, require_utc, utc_now
from .errors import InvariantViolation
from .ids import ActionId, ArtifactId, AssetId, EngagementId, EvidenceId, new_id


@dataclass(frozen=True, slots=True)
class ArtifactRef:
    id: ArtifactId
    engagement_id: EngagementId | None
    sha256: Fingerprint
    size: int
    media_type: str
    source_action_id: ActionId | None
    role: str
    created_at: datetime
    acl: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.size < 0:
            raise InvariantViolation("Artifact size cannot be negative")
        require_text(self.media_type, "artifact media type")
        require_text(self.role, "artifact role")
        require_utc(self.created_at, "artifact creation time")
        if len(set(self.acl)) != len(self.acl):
            raise InvariantViolation("Artifact ACL entries must be unique")

    @classmethod
    def create(
        cls,
        engagement_id: EngagementId | None,
        payload: bytes,
        media_type: str,
        role: str,
        *,
        source_action_id: ActionId | None = None,
        acl: tuple[str, ...] = (),
        artifact_id: ArtifactId | None = None,
        created_at: datetime | None = None,
    ) -> ArtifactRef:
        return cls(
            artifact_id or ArtifactId(new_id()),
            engagement_id,
            Fingerprint.for_bytes(payload),
            len(payload),
            media_type,
            source_action_id,
            role,
            created_at or utc_now(),
            acl,
        )


@dataclass(frozen=True, slots=True)
class EvidenceQuote:
    text: str
    byte_offset: int
    byte_length: int

    def __post_init__(self) -> None:
        require_text(self.text, "evidence quote")
        if self.byte_offset < 0 or self.byte_length < 1:
            raise InvariantViolation("Evidence quote requires a non-empty byte range")


class EvidenceRole(StrEnum):
    CONTEXT = "context"
    BASELINE = "baseline"
    PROOF = "proof"
    VERIFICATION = "verification"
    NEGATIVE_CONTROL = "negative_control"
    COUNTEREVIDENCE = "counterevidence"


@dataclass(frozen=True, slots=True)
class Evidence:
    id: EvidenceId
    engagement_id: EngagementId | None
    artifact: ArtifactRef
    role: EvidenceRole
    source: str
    captured_at: datetime
    quote: EvidenceQuote | None = None
    redaction_of: EvidenceId | None = None
    asset_ids: tuple[AssetId, ...] = ()
    scope_version: int = 1
    target_build: str = "unknown"
    session_version: str = "unknown"

    def __post_init__(self) -> None:
        require_text(self.source, "evidence source")
        require_utc(self.captured_at, "evidence capture time")
        if self.engagement_id != self.artifact.engagement_id:
            raise InvariantViolation("Evidence and artifact must belong to the same engagement")
        if self.redaction_of == self.id:
            raise InvariantViolation("Evidence cannot redact itself")
        if self.scope_version < 1:
            raise InvariantViolation("Evidence scope version must be positive")
        require_text(self.target_build, "evidence target build")
        require_text(self.session_version, "evidence session version")
        if len(set(self.asset_ids)) != len(self.asset_ids):
            raise InvariantViolation("Evidence assets must be unique")

    @classmethod
    def capture(
        cls,
        artifact: ArtifactRef,
        role: EvidenceRole,
        source: str,
        *,
        quote: EvidenceQuote | None = None,
        captured_at: datetime | None = None,
        asset_ids: tuple[AssetId, ...] = (),
        scope_version: int = 1,
        target_build: str = "unknown",
        session_version: str = "unknown",
        evidence_id: EvidenceId | None = None,
        redaction_of: EvidenceId | None = None,
    ) -> Evidence:
        return cls(
            evidence_id or EvidenceId(new_id()),
            artifact.engagement_id,
            artifact,
            role,
            source,
            captured_at or utc_now(),
            quote,
            redaction_of=redaction_of,
            asset_ids=asset_ids,
            scope_version=scope_version,
            target_build=target_build,
            session_version=session_version,
        )

    def redacted(self, artifact: ArtifactRef, quote: EvidenceQuote | None = None) -> Evidence:
        if artifact.engagement_id != self.engagement_id:
            raise InvariantViolation("Redacted artifact must belong to the same engagement")
        return Evidence(
            EvidenceId(new_id()),
            self.engagement_id,
            artifact,
            self.role,
            self.source,
            self.captured_at,
            quote,
            self.id,
            self.asset_ids,
            self.scope_version,
            self.target_build,
            self.session_version,
        )
