from __future__ import annotations

from datetime import datetime
from typing import Protocol, runtime_checkable

from dnoscanner.domain.evidence import ArtifactRef
from dnoscanner.domain.ids import ActionId, ArtifactId, EngagementId


class ArtifactIntegrityError(RuntimeError):
    pass


class ArtifactStore(Protocol):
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
    ) -> ArtifactRef: ...

    async def get(self, artifact: ArtifactRef) -> bytes: ...


@runtime_checkable
class RetainedArtifactStore(Protocol):
    async def delete(self, artifact: ArtifactRef) -> None: ...


@runtime_checkable
class RangedArtifactStore(Protocol):
    async def read_range(self, artifact: ArtifactRef, *, offset: int, limit: int) -> bytes: ...
