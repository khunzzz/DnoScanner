from __future__ import annotations

from enum import StrEnum
from typing import Protocol

from pydantic import BaseModel, ConfigDict

from dnoscanner.domain.ids import EngagementId
from dnoscanner.domain.secrets import SecretRef


class SecretAccessMode(StrEnum):
    REFERENCE = "reference"
    STRUCTURE = "structure"
    MATERIAL = "material"


class SecretStructure(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    type: str
    claims: dict[str, str]
    redacted: bool = True


class SecretVault(Protocol):
    async def create(
        self, engagement_id: EngagementId, payload: bytes, *, secret_id: str | None = None
    ) -> SecretRef: ...

    async def rotate(self, reference: SecretRef, payload: bytes) -> SecretRef: ...

    async def revoke(self, reference: SecretRef) -> None: ...

    async def reference(self, reference: SecretRef) -> str: ...

    async def structure(self, reference: SecretRef) -> SecretStructure: ...

    async def material(self, reference: SecretRef, *, capability: str) -> bytes: ...
