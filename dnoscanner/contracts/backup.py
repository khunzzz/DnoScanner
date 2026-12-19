from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from dnoscanner.domain.common import Fingerprint
from dnoscanner.domain.evidence import ArtifactRef
from dnoscanner.domain.ids import WorkspaceId


class SchemaMigrationVersion(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    checksum: str = Field(pattern=r"^[0-9a-f]{64}$")


class VaultBackupMetadata(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    mode: Literal["references"] = "references"
    key_fingerprint: Fingerprint | None = None
    algorithm: str = "AES-256-GCM"


class BackupManifest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal[1] = 1
    backup_id: UUID
    workspace_id: WorkspaceId
    created_at: datetime
    package_version: str
    migrations: tuple[SchemaMigrationVersion, ...]
    configuration: dict[str, str] = {}
    vault: VaultBackupMetadata = VaultBackupMetadata()
    nonce_base64: str
    key_fingerprint: Fingerprint
    payload_sha256: Fingerprint
    payload_size: int = Field(ge=1)
    aggregate_count: int = Field(ge=0)
    artifact_count: int = Field(ge=0)


class BackupArtifact(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    reference: ArtifactRef
    payload_base64: str


class BackupPayload(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal[1] = 1
    tables: dict[str, tuple[dict[str, object], ...]]
    artifacts: tuple[BackupArtifact, ...]


class BackupVerification(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    valid: bool
    backup_id: UUID
    workspace_id: WorkspaceId
    aggregate_count: int = Field(ge=0)
    artifact_count: int = Field(ge=0)


class BackupRestoreResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    backup_id: UUID
    workspace_id: WorkspaceId
    aggregate_count: int = Field(ge=0)
    artifact_count: int = Field(ge=0)
