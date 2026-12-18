from __future__ import annotations

from collections.abc import Callable

from dnoscanner.application.errors import AggregateNotFound
from dnoscanner.application.unit_of_work import UnitOfWork
from dnoscanner.contracts.caido import CaidoFindingReceipt, CaidoHealth
from dnoscanner.domain.finding import VerificationState
from dnoscanner.domain.ids import EngagementId, FindingId, WorkspaceId
from dnoscanner.ports.caido import CaidoGateway


class CaidoService:
    def __init__(self, uow_factory: Callable[[], UnitOfWork], gateway: CaidoGateway) -> None:
        self._uow_factory = uow_factory
        self._gateway = gateway

    async def health(self) -> CaidoHealth:
        return await self._gateway.health()

    async def export_finding(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        finding_id: FindingId,
        request_id: str,
    ) -> CaidoFindingReceipt:
        if not request_id.strip():
            raise ValueError("Caido request ID is required")
        async with self._uow_factory() as uow:
            finding = await uow.findings.get(workspace_id, finding_id)
            await uow.commit()
        if finding is None or finding.engagement_id != engagement_id:
            raise AggregateNotFound("finding", finding_id)
        if finding.verification != VerificationState.CONFIRMED:
            raise ValueError("Only confirmed findings can be exported to Caido")
        return await self._gateway.publish_finding(request_id, finding)
