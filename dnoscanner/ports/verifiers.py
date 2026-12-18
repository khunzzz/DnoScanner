from __future__ import annotations

from enum import StrEnum
from typing import Protocol

from pydantic import BaseModel, ConfigDict

from dnoscanner.domain.evidence import Evidence
from dnoscanner.domain.ids import AssetId, FindingId
from dnoscanner.domain.verification import VerificationProfile


class VerificationContext(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    finding_id: FindingId
    vulnerability_class: str
    asset_ids: tuple[AssetId, ...]
    evidence: tuple[Evidence, ...]
    profile: VerificationProfile


class Verdict(StrEnum):
    CONFIRMED = "confirmed"
    REJECTED = "rejected"
    INCONCLUSIVE = "inconclusive"


class VerifierProposal(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    verdict: Verdict
    notes: tuple[str, ...] = ()


class VerifierRuntime(Protocol):
    async def verify(self, context: VerificationContext) -> VerifierProposal: ...
