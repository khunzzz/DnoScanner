from __future__ import annotations

from pathlib import Path

import pytest

from dnoscanner.domain.secrets import SecretRef
from dnoscanner.infrastructure.secrets.local import LocalSecretVault, SecretVaultError


@pytest.mark.asyncio
async def test_local_vault_encrypts_rotates_and_revokes(engagement_id, tmp_path: Path) -> None:
    vault = LocalSecretVault(tmp_path)
    reference = await vault.create(engagement_id, b"raw-secret")

    assert await vault.material(reference, capability="http.replay") == b"raw-secret"
    assert b"raw-secret" not in b"".join(path.read_bytes() for path in tmp_path.rglob("*") if path.is_file())

    rotated = await vault.rotate(reference, b"next-secret")
    assert rotated == SecretRef(reference.id, engagement_id, 2)
    assert await vault.material(rotated, capability="http.replay") == b"next-secret"
    with pytest.raises(SecretVaultError):
        await vault.rotate(reference, b"stale")

    await vault.revoke(rotated)
    with pytest.raises(SecretVaultError):
        await vault.material(rotated, capability="http.replay")


@pytest.mark.asyncio
async def test_local_vault_rejects_raw_secret_without_capability(engagement_id, tmp_path: Path) -> None:
    reference = await LocalSecretVault(tmp_path).create(engagement_id, b"secret")

    with pytest.raises(SecretVaultError):
        await LocalSecretVault(tmp_path).material(reference, capability="unknown")
