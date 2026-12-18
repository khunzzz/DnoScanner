from __future__ import annotations

import asyncio
import base64
import fcntl
import json
import os
import re
from contextlib import AbstractContextManager
from pathlib import Path
from uuid import UUID, uuid4

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from dnoscanner.domain.ids import EngagementId
from dnoscanner.domain.secrets import SecretRef
from dnoscanner.ports.secrets import SecretStructure


class SecretVaultError(RuntimeError):
    pass


class LocalSecretVault:
    def __init__(self, root: Path) -> None:
        self._root = root.resolve()
        self._lock = asyncio.Lock()

    async def create(self, engagement_id: EngagementId, payload: bytes, *, secret_id: str | None = None) -> SecretRef:
        identifier = secret_id or uuid4().hex
        if re.fullmatch(r"[0-9a-f]{32}", identifier) is None:
            raise SecretVaultError("Secret ID must be a lowercase UUID hex value")
        async with self._lock:
            return await asyncio.to_thread(self._create_locked, engagement_id, identifier, payload)

    async def rotate(self, reference: SecretRef, payload: bytes) -> SecretRef:
        async with self._lock:
            return await asyncio.to_thread(self._rotate_locked, reference, payload)

    async def revoke(self, reference: SecretRef) -> None:
        await asyncio.to_thread(self._revoke_sync, reference)

    async def reference(self, reference: SecretRef) -> str:
        self._validate(reference)
        return reference.key

    async def structure(self, reference: SecretRef) -> SecretStructure:
        self._validate(reference)
        return SecretStructure(type="opaque", claims={"engagement_id": str(reference.engagement_id)})

    async def material(self, reference: SecretRef, *, capability: str) -> bytes:
        if capability not in {
            "http.replay",
            "session.refresh",
            "browser.use",
            "sandbox.shell",
            "knowledge.read",
            "registration",
        }:
            raise SecretVaultError(f"Secret capability is not allowed: {capability}")
        return await asyncio.to_thread(self._material_sync, reference)

    def _create_locked(self, engagement_id: EngagementId, identifier: str, payload: bytes) -> SecretRef:
        reference = SecretRef(identifier, engagement_id, 1)
        path = self._secret_path(reference)
        with self._directory_lock(engagement_id, identifier):
            if path.exists():
                if self._material_sync(reference) != payload:
                    raise SecretVaultError("Deterministic secret ID is already bound to another value")
                return reference
            self._write(reference, payload)
        return reference

    def _rotate_locked(self, reference: SecretRef, payload: bytes) -> SecretRef:
        self._validate(reference)
        directory = self._directory(reference.engagement_id, reference.id)
        versions = [int(path.stem) for path in directory.glob("*.json") if path.stem.isdigit()]
        if not versions or reference.version != max(versions):
            raise SecretVaultError("Only the latest secret version can be rotated")
        rotated = SecretRef(reference.id, reference.engagement_id, reference.version + 1)
        with self._directory_lock(reference.engagement_id, reference.id):
            self._write(rotated, payload)
        return rotated

    def _material_sync(self, reference: SecretRef) -> bytes:
        self._validate(reference)
        path = self._secret_path(reference)
        try:
            envelope = json.loads(path.read_text(encoding="utf-8"))
            nonce = base64.b64decode(envelope["nonce"], validate=True)
            ciphertext = base64.b64decode(envelope["ciphertext"], validate=True)
            if envelope["engagement_id"] != str(reference.engagement_id) or envelope["version"] != reference.version:
                raise SecretVaultError("Secret metadata does not match its reference")
            return AESGCM(self._key()).decrypt(nonce, ciphertext, self._aad(reference))
        except SecretVaultError:
            raise
        except (OSError, KeyError, ValueError, json.JSONDecodeError) as exc:
            raise SecretVaultError("Cannot read secret material") from exc

    def _write(self, reference: SecretRef, payload: bytes) -> None:
        path = self._secret_path(reference)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        nonce = os.urandom(12)
        ciphertext = AESGCM(self._key()).encrypt(nonce, payload, self._aad(reference))
        envelope = {
            "version": reference.version,
            "engagement_id": str(reference.engagement_id),
            "nonce": base64.b64encode(nonce).decode("ascii"),
            "ciphertext": base64.b64encode(ciphertext).decode("ascii"),
        }
        self._atomic_write(path, json.dumps(envelope, sort_keys=True, separators=(",", ":")).encode())

    def _revoke_sync(self, reference: SecretRef) -> None:
        self._validate(reference)
        self._atomic_write(self._directory(reference.engagement_id, reference.id) / "revoked", b"")

    def _validate(self, reference: SecretRef) -> None:
        if re.fullmatch(r"[0-9a-f]{32}", reference.id) is None:
            raise SecretVaultError("Invalid secret ID")
        if (self._directory(reference.engagement_id, reference.id) / "revoked").exists():
            raise SecretVaultError("Secret has been revoked")

    def _key(self) -> bytes:
        self._root.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = self._root / "master.key"
        try:
            descriptor = os.open(path, os.O_RDONLY)
        except FileNotFoundError:
            try:
                descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                return path.read_bytes()
            else:
                key = os.urandom(32)
                os.write(descriptor, key)
                os.fsync(descriptor)
                os.close(descriptor)
                return key
        else:
            try:
                key = os.read(descriptor, 32)
            finally:
                os.close(descriptor)
        if len(key) != 32:
            raise SecretVaultError("Vault master key must contain 32 bytes")
        return key

    @staticmethod
    def _aad(reference: SecretRef) -> bytes:
        return f"{reference.engagement_id}:{reference.id}:{reference.version}".encode()

    def _directory(self, engagement_id: EngagementId, identifier: str) -> Path:
        return self._root / str(UUID(str(engagement_id))) / identifier

    def _secret_path(self, reference: SecretRef) -> Path:
        return self._directory(reference.engagement_id, reference.id) / f"{reference.version}.json"

    def _directory_lock(self, engagement_id: EngagementId, identifier: str) -> AbstractContextManager[None]:
        vault = self

        class Lock:
            def __enter__(self) -> None:
                directory = vault._directory(engagement_id, identifier)
                directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                self.stream = (directory / ".lock").open("a+b")
                fcntl.flock(self.stream.fileno(), fcntl.LOCK_EX)

            def __exit__(self, *args: object) -> None:
                fcntl.flock(self.stream.fileno(), fcntl.LOCK_UN)
                self.stream.close()

        return Lock()

    @staticmethod
    def _atomic_write(path: Path, payload: bytes) -> None:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
        try:
            with temporary.open("xb") as stream:
                os.chmod(temporary, 0o600)
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
