from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from dnoscanner.domain.ids import FindingId


class CaidoModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class CaidoHealth(CaidoModel):
    connected: bool
    endpoint: str
    viewer_type: str
    proxy_url: str


class CaidoFindingReceipt(CaidoModel):
    finding_id: FindingId
    caido_finding_id: str = Field(min_length=1)
    request_id: str = Field(min_length=1)
    dedupe_key: str = Field(min_length=1)
