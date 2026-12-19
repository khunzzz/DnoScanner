from __future__ import annotations

from typing import Protocol

from dnoscanner.contracts.workflows import AutonomousControl
from dnoscanner.domain.ids import EngagementId, WorkspaceId


class AutonomousControlGateway(Protocol):
    async def control(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        operation: AutonomousControl,
    ) -> str: ...
