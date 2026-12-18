from __future__ import annotations

from typing import Protocol

from dnoscanner.contracts.caido import CaidoFindingReceipt, CaidoHealth
from dnoscanner.domain.finding import Finding


class CaidoGateway(Protocol):
    async def health(self) -> CaidoHealth: ...

    async def publish_finding(self, request_id: str, finding: Finding) -> CaidoFindingReceipt: ...
