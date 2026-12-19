from __future__ import annotations

import base64
import io
import os
import stat
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from uuid import UUID, uuid4

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import TypeAdapter, ValidationError

from dnoscanner import __version__
from dnoscanner.application.unit_of_work import UnitOfWork
from dnoscanner.contracts.backup import (
    BackupArtifact,
    BackupManifest,
    BackupPayload,
    BackupRestoreResult,
    BackupVerification,
    VaultBackupMetadata,
)
from dnoscanner.contracts.events import EventEnvelope
from dnoscanner.domain.common import Fingerprint, canonical_json
from dnoscanner.domain.evidence import ArtifactRef
from dnoscanner.domain.ids import WorkspaceId
from dnoscanner.ports.artifacts import ArtifactStore
from dnoscanner.ports.backup import BackupStore, VaultBackupMetadataProvider
from dnoscanner.ports.clock import Clock

MAX_MANIFEST_BYTES = 1_000_000
MAX_BACKUP_PAYLOAD_BYTES = 500_000_000


class BackupError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class CreatedBackup:
    payload: bytes
    key: bytes
    manifest: BackupManifest


class BackupService:
    def __init__(
        self,
        uow_factory: Callable[[], UnitOfWork],
        store: BackupStore,
        artifacts: ArtifactStore,
        clock: Clock,
        *,
        vault: VaultBackupMetadataProvider | None = None,
        configuration: dict[str, str] | None = None,
    ) -> None:
        self._uow_factory = uow_factory
        self._store = store
        self._artifacts = artifacts
        self._clock = clock
        self._vault = vault
        self._configuration = configuration or {}

    async def create(self, workspace_id: WorkspaceId, *, key: bytes | None = None) -> CreatedBackup:
        key = key or os.urandom(32)
        if len(key) != 32:
            raise ValueError("Backup key must contain 32 bytes")
        tables = await self._store.export(workspace_id)
        artifact_refs = self._artifact_refs(tables)
        artifacts = []
        for reference in artifact_refs:
            artifact_payload = await self._artifacts.get(reference)
            artifacts.append(
                BackupArtifact(reference=reference, payload_base64=base64.b64encode(artifact_payload).decode("ascii"))
            )
        backup_payload = BackupPayload(tables=tables, artifacts=tuple(artifacts))
        plaintext = canonical_json(backup_payload.model_dump(mode="json")).encode("utf-8")
        if len(plaintext) > MAX_BACKUP_PAYLOAD_BYTES:
            raise BackupError("Backup payload exceeds size limit")
        backup_id = uuid4()
        nonce = os.urandom(12)
        ciphertext = AESGCM(key).encrypt(nonce, plaintext, self._aad(backup_id, workspace_id))
        vault_metadata = VaultBackupMetadata(
            key_fingerprint=Fingerprint(self._vault.backup_key_fingerprint()) if self._vault is not None else None
        )
        manifest = BackupManifest(
            backup_id=backup_id,
            workspace_id=workspace_id,
            created_at=self._clock.now(),
            package_version=__version__,
            migrations=await self._store.schema_versions(),
            configuration=self._configuration,
            vault=vault_metadata,
            nonce_base64=base64.b64encode(nonce).decode("ascii"),
            key_fingerprint=Fingerprint.for_bytes(key),
            payload_sha256=Fingerprint.for_bytes(ciphertext),
            payload_size=len(ciphertext),
            aggregate_count=len(tables.get("domain_aggregates", ())),
            artifact_count=len(artifacts),
        )
        archive = self._write_archive(manifest, ciphertext)
        await self._audit(workspace_id, manifest, "backup.created", None)
        return CreatedBackup(archive, key, manifest)

    async def inspect(self, payload: bytes) -> BackupManifest:
        manifest, _ = self._read_archive(payload)
        return manifest

    async def verify(self, payload: bytes, key: bytes) -> BackupVerification:
        manifest, _ = self._verified(payload, key)
        return BackupVerification(
            valid=True,
            backup_id=manifest.backup_id,
            workspace_id=manifest.workspace_id,
            aggregate_count=manifest.aggregate_count,
            artifact_count=manifest.artifact_count,
        )

    async def restore(
        self,
        payload: bytes,
        key: bytes,
        *,
        actor: str,
        correlation_id: UUID,
    ) -> BackupRestoreResult:
        manifest, decrypted = self._verified(payload, key)
        if await self._store.schema_versions() != manifest.migrations:
            raise BackupError("Backup schema migrations do not match the restore environment")
        expected_vault_key = manifest.vault.key_fingerprint
        if expected_vault_key is not None and (
            self._vault is None or self._vault.backup_key_fingerprint() != expected_vault_key.value
        ):
            raise BackupError("Vault key does not match the backup metadata")
        for artifact in decrypted.artifacts:
            restored = await self._artifacts.put(
                artifact.reference.engagement_id,
                base64.b64decode(artifact.payload_base64, validate=True),
                artifact.reference.media_type,
                artifact.reference.role,
                source_action_id=artifact.reference.source_action_id,
                acl=artifact.reference.acl,
                artifact_id=artifact.reference.id,
                created_at=artifact.reference.created_at,
            )
            if restored != artifact.reference:
                raise BackupError("Restored artifact metadata mismatch")
        await self._store.restore(manifest.workspace_id, decrypted.tables)
        await self._audit(manifest.workspace_id, manifest, "backup.restored", correlation_id, actor)
        return BackupRestoreResult(
            backup_id=manifest.backup_id,
            workspace_id=manifest.workspace_id,
            aggregate_count=manifest.aggregate_count,
            artifact_count=manifest.artifact_count,
        )

    def _verified(self, payload: bytes, key: bytes) -> tuple[BackupManifest, BackupPayload]:
        manifest, ciphertext = self._read_archive(payload)
        try:
            if len(key) != 32 or Fingerprint.for_bytes(key) != manifest.key_fingerprint:
                raise BackupError("Backup key or payload is invalid")
            if len(ciphertext) != manifest.payload_size or Fingerprint.for_bytes(ciphertext) != manifest.payload_sha256:
                raise BackupError("Backup key or payload is invalid")
            nonce = base64.b64decode(manifest.nonce_base64, validate=True)
            plaintext = AESGCM(key).decrypt(nonce, ciphertext, self._aad(manifest.backup_id, manifest.workspace_id))
            decrypted = BackupPayload.model_validate_json(plaintext)
        except (InvalidTag, ValueError, ValidationError) as exc:
            raise BackupError("Backup key or payload is invalid") from exc
        if len(decrypted.tables.get("domain_aggregates", ())) != manifest.aggregate_count:
            raise BackupError("Backup aggregate count mismatch")
        if len(decrypted.artifacts) != manifest.artifact_count:
            raise BackupError("Backup artifact count mismatch")
        for artifact in decrypted.artifacts:
            try:
                content = base64.b64decode(artifact.payload_base64, validate=True)
            except ValueError as exc:
                raise BackupError("Backup artifact encoding is invalid") from exc
            if len(content) != artifact.reference.size or Fingerprint.for_bytes(content) != artifact.reference.sha256:
                raise BackupError("Backup artifact integrity mismatch")
        return manifest, decrypted

    @staticmethod
    def _artifact_refs(tables: dict[str, tuple[dict[str, object], ...]]) -> tuple[ArtifactRef, ...]:
        adapter = TypeAdapter(ArtifactRef)
        refs = [
            adapter.validate_python(row.get("payload"))
            for row in tables.get("domain_aggregates", ())
            if row.get("aggregate_type") == "artifact"
        ]
        return tuple(sorted(refs, key=lambda item: str(item.id)))

    @staticmethod
    def _aad(backup_id: UUID, workspace_id: WorkspaceId) -> bytes:
        return canonical_json(
            {"schema_version": 1, "backup_id": str(backup_id), "workspace_id": str(workspace_id)}
        ).encode("utf-8")

    @staticmethod
    def _write_archive(manifest: BackupManifest, ciphertext: bytes) -> bytes:
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            for name, payload, compression in (
                ("manifest.json", manifest.model_dump_json().encode("utf-8"), zipfile.ZIP_DEFLATED),
                ("payload.bin", ciphertext, zipfile.ZIP_STORED),
            ):
                info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
                info.compress_type = compression
                info.external_attr = 0o600 << 16
                archive.writestr(info, payload)
        return buffer.getvalue()

    @staticmethod
    def _read_archive(payload: bytes) -> tuple[BackupManifest, bytes]:
        try:
            with zipfile.ZipFile(io.BytesIO(payload)) as archive:
                infos = archive.infolist()
                if len(infos) != 2 or {item.filename for item in infos} != {"manifest.json", "payload.bin"}:
                    raise BackupError("Backup archive must contain only manifest.json and payload.bin")
                if any(
                    item.is_dir()
                    or stat.S_ISLNK(item.external_attr >> 16)
                    or "/" in item.filename
                    or "\\" in item.filename
                    for item in infos
                ):
                    raise BackupError("Backup archive contains unsafe entries")
                manifest_info = archive.getinfo("manifest.json")
                payload_info = archive.getinfo("payload.bin")
                if manifest_info.file_size > MAX_MANIFEST_BYTES:
                    raise BackupError("Backup manifest exceeds size limit")
                if payload_info.file_size > MAX_BACKUP_PAYLOAD_BYTES:
                    raise BackupError("Backup payload exceeds size limit")
                if (
                    manifest_info.file_size > 0
                    and manifest_info.compress_size > 0
                    and manifest_info.file_size // manifest_info.compress_size > 100
                ):
                    raise BackupError("Backup manifest exceeds compression ratio limit")
                manifest = BackupManifest.model_validate_json(archive.read(manifest_info))
                ciphertext = archive.read(payload_info)
                if len(ciphertext) != payload_info.file_size:
                    raise BackupError("Backup payload size mismatch")
                return manifest, ciphertext
        except (zipfile.BadZipFile, ValidationError, ValueError) as exc:
            raise BackupError("Backup archive is invalid") from exc

    async def _audit(
        self,
        workspace_id: WorkspaceId,
        manifest: BackupManifest,
        event_type: str,
        correlation_id: UUID | None,
        actor: str = "operator",
    ) -> None:
        async with self._uow_factory() as uow:
            await uow.events.append(
                workspace_id,
                EventEnvelope.create(
                    event_type=event_type,
                    schema_version=1,
                    occurred_at=self._clock.now(),
                    workspace_id=workspace_id,
                    aggregate_type="backup",
                    aggregate_id=manifest.backup_id,
                    aggregate_version=1,
                    actor=actor,
                    correlation_id=correlation_id or uuid4(),
                    payload={
                        "payload_sha256": manifest.payload_sha256.value,
                        "aggregate_count": manifest.aggregate_count,
                        "artifact_count": manifest.artifact_count,
                    },
                ),
            )
            await uow.commit()
