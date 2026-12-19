from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from dnoscanner.domain.secrets import SecretRef
from dnoscanner.infrastructure.secrets.local import LocalSecretVault, SecretVaultError


@pytest.mark.asyncio
async def test_local_vault_encrypts_rotates_and_revokes(engagement_id, tmp_path: Path) -> None:
    vault = LocalSecretVault(tmp_path)
    reference = await vault.create(engagement_id, b"raw-secret")

    assert await vault.material(reference, capability="http.replay") == b"raw-secret"
    stored = await asyncio.to_thread(
        lambda: b"".join(path.read_bytes() for path in tmp_path.rglob("*") if path.is_file())
    )
    assert b"raw-secret" not in stored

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


@pytest.mark.asyncio
async def test_local_vault_master_key_creation_is_concurrency_safe(engagement_id, tmp_path: Path) -> None:
    vaults = [LocalSecretVault(tmp_path) for _ in range(8)]
    references = await asyncio.gather(
        *(vault.create(engagement_id, f"secret-{index}".encode()) for index, vault in enumerate(vaults))
    )

    assert len((tmp_path / "master.key").read_bytes()) == 32
    for index, (vault, reference) in enumerate(zip(vaults, references, strict=True)):
        assert await vault.material(reference, capability="http.replay") == f"secret-{index}".encode()
