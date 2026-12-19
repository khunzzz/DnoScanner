from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path

import pytest

from dnoscanner.domain.ids import EngagementId
from dnoscanner.infrastructure.artifacts.local import LocalArtifactStore
from dnoscanner.infrastructure.errors import ArtifactIntegrityError


@pytest.mark.asyncio
async def test_artifact_store_is_content_addressed_and_reusable(
    engagement_id: EngagementId,
    tmp_path: Path,
    now: datetime,
) -> None:
    store = LocalArtifactStore(tmp_path)

    first, second = await asyncio.gather(
        store.put(engagement_id, b"raw response", "text/plain", "user_a", created_at=now),
        store.put(engagement_id, b"raw response", "text/plain", "user_a", created_at=now),
    )

    assert first.sha256 == second.sha256
    assert first.id != second.id
    assert await store.get(first) == b"raw response"
    assert await store.get(second) == b"raw response"
    files = await asyncio.to_thread(lambda: [path for path in tmp_path.rglob("*") if path.is_file()])
    assert len(files) == 1


@pytest.mark.asyncio
async def test_artifact_store_detects_corruption(
    engagement_id: EngagementId,
    tmp_path: Path,
) -> None:
    store = LocalArtifactStore(tmp_path)
    artifact = await store.put(engagement_id, b"proof", "text/plain", "user_a")
    path = tmp_path / artifact.sha256.value[:2] / artifact.sha256.value
    path.write_bytes(b"XXXXX")

    with pytest.raises(ArtifactIntegrityError, match="hash"):
        await store.get(artifact)


@pytest.mark.asyncio
async def test_artifact_range_is_bounded_and_integrity_checked(engagement_id: EngagementId, tmp_path: Path) -> None:
    store = LocalArtifactStore(tmp_path)
    artifact = await store.put(engagement_id, b"0123456789", "text/plain", "user_a")

    assert await store.read_range(artifact, offset=2, limit=3) == b"234"
    assert await store.read_range(artifact, offset=10, limit=1) == b""
    with pytest.raises(ValueError, match="byte range"):
        await store.read_range(artifact, offset=-1, limit=1)

    path = tmp_path / artifact.sha256.value[:2] / artifact.sha256.value
    path.write_bytes(b"corrupted")
    with pytest.raises(ArtifactIntegrityError, match="integrity"):
        await store.read_range(artifact, offset=0, limit=2)
