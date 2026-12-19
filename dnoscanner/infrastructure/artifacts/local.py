from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from dnoscanner.domain.common import Fingerprint
from dnoscanner.domain.evidence import ArtifactRef
from dnoscanner.domain.ids import ActionId, ArtifactId, EngagementId

from ..errors import ArtifactIntegrityError


class LocalArtifactStore:
    def __init__(self, root: Path) -> None:
        self._root = root.resolve()

    async def put(
        self,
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
        artifact = ArtifactRef.create(
            engagement_id,
            payload,
            media_type,
            role,
            source_action_id=source_action_id,
            acl=acl,
            artifact_id=artifact_id,
            created_at=created_at,
        )
        await asyncio.to_thread(self._write_immutable, artifact.sha256, payload)
        return artifact

    async def get(self, artifact: ArtifactRef) -> bytes:
        return await asyncio.to_thread(self._read_verified, artifact)

    async def read_range(self, artifact: ArtifactRef, *, offset: int, limit: int) -> bytes:
        return await asyncio.to_thread(self._read_range_verified, artifact, offset, limit)

    async def delete(self, artifact: ArtifactRef) -> None:
        await asyncio.to_thread(self._delete, artifact)

    def _delete(self, artifact: ArtifactRef) -> None:
        path = self._path(artifact.sha256)
        try:
            path.unlink(missing_ok=True)
            if path.parent.exists():
                descriptor = os.open(path.parent, os.O_RDONLY)
                try:
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
        except OSError as exc:
            raise ArtifactIntegrityError(f"Cannot delete artifact {artifact.id}: {exc}") from exc

    def _read_range_verified(self, artifact: ArtifactRef, offset: int, limit: int) -> bytes:
        if offset < 0 or limit < 1 or offset > artifact.size:
            raise ValueError("Invalid artifact byte range")
        path = self._path(artifact.sha256)
        digest = hashlib.sha256()
        size = 0
        try:
            with path.open("rb") as stream:
                while chunk := stream.read(1024 * 1024):
                    digest.update(chunk)
                    size += len(chunk)
                if size != artifact.size or digest.hexdigest() != artifact.sha256.value:
                    raise ArtifactIntegrityError(f"Artifact {artifact.id} failed integrity verification")
                stream.seek(offset)
                return stream.read(min(limit, artifact.size - offset))
        except OSError as exc:
            raise ArtifactIntegrityError(f"Cannot read artifact {artifact.id}: {exc}") from exc

    def _path(self, fingerprint: Fingerprint) -> Path:
        return self._root / fingerprint.value[:2] / fingerprint.value

    def _write_immutable(self, fingerprint: Fingerprint, payload: bytes) -> None:
        path = self._path(fingerprint)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        temporary = path.parent / f".{fingerprint.value}.{uuid4().hex}.tmp"
        try:
            with temporary.open("xb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            temporary.chmod(0o600)
            with contextlib.suppress(FileExistsError):
                os.link(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
        self._verify(path, fingerprint, len(payload))

    def _read_verified(self, artifact: ArtifactRef) -> bytes:
        path = self._path(artifact.sha256)
        try:
            payload = path.read_bytes()
        except OSError as exc:
            raise ArtifactIntegrityError(f"Cannot read artifact {artifact.id}: {exc}") from exc
        if len(payload) != artifact.size:
            raise ArtifactIntegrityError(f"Artifact {artifact.id} size does not match metadata")
        if Fingerprint.for_bytes(payload) != artifact.sha256:
            raise ArtifactIntegrityError(f"Artifact {artifact.id} hash does not match metadata")
        return payload

    def _verify(self, path: Path, fingerprint: Fingerprint, size: int) -> None:
        try:
            payload = path.read_bytes()
        except OSError as exc:
            raise ArtifactIntegrityError(f"Cannot verify artifact {fingerprint}: {exc}") from exc
        if len(payload) != size or Fingerprint.for_bytes(payload) != fingerprint:
            raise ArtifactIntegrityError(f"Artifact {fingerprint} failed integrity verification")
