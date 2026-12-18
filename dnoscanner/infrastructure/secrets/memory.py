from __future__ import annotations

import asyncio
from uuid import uuid4

from dnoscanner.domain.ids import EngagementId
from dnoscanner.domain.secrets import SecretRef
from dnoscanner.ports.secrets import SecretStructure


class InMemorySecretVault:
    def __init__(self) -> None:
        self._values: dict[str, dict[int, bytes]] = {}
        self._engagements: dict[str, EngagementId] = {}
        self._revoked: set[str] = set()
        self._lock = asyncio.Lock()

    async def create(self, engagement_id: EngagementId, payload: bytes, *, secret_id: str | None = None) -> SecretRef:
        identifier = secret_id or uuid4().hex
        async with self._lock:
            self._engagements.setdefault(identifier, engagement_id)
            if self._engagements[identifier] != engagement_id:
                raise ValueError("Secret belongs to another engagement")
            values = self._values.setdefault(identifier, {})
            if 1 in values and values[1] != payload:
                raise ValueError("Secret ID is already bound to another value")
            values[1] = payload
            return SecretRef(identifier, engagement_id)

    async def rotate(self, reference: SecretRef, payload: bytes) -> SecretRef:
        async with self._lock:
            self._check(reference)
            if reference.version != max(self._values[reference.id]):
                raise ValueError("Only latest secret can rotate")
            rotated = SecretRef(reference.id, reference.engagement_id, reference.version + 1)
            self._values[reference.id][rotated.version] = payload
            return rotated

    async def revoke(self, reference: SecretRef) -> None:
        self._check(reference)
        self._revoked.add(reference.id)

    async def reference(self, reference: SecretRef) -> str:
        self._check(reference)
        return reference.key

    async def structure(self, reference: SecretRef) -> SecretStructure:
        self._check(reference)
        return SecretStructure(type="opaque", claims={"engagement_id": str(reference.engagement_id)})

    async def material(self, reference: SecretRef, *, capability: str) -> bytes:
        if not capability:
            raise ValueError("Secret capability is required")
        self._check(reference)
        return self._values[reference.id][reference.version]

    def _check(self, reference: SecretRef) -> None:
        if (
            reference.id in self._revoked
            or self._engagements.get(reference.id) != reference.engagement_id
            or reference.version not in self._values.get(reference.id, {})
        ):
            raise KeyError(reference.key)
