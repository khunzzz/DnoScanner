from __future__ import annotations

from uuid import uuid4

from dnoscanner.application.watch import WatchService
from dnoscanner.application.workers import WorkerRegistry
from dnoscanner.contracts.watch import WatchSnapshot
from dnoscanner.contracts.workflows import AutonomousControl
from dnoscanner.domain.ids import EngagementId, WorkerId, WorkspaceId
from dnoscanner.domain.security import AccessPolicy, Permission, Principal
from dnoscanner.domain.worker import WorkerRegistration
from dnoscanner.ports.control import AutonomousControlGateway


class RemoteWatchService:
    def __init__(self, watch: WatchService, access: AccessPolicy | None = None) -> None:
        self._watch = watch
        self._access = access or AccessPolicy()

    async def poll(
        self,
        principal: Principal,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        *,
        after: int = 0,
        limit: int = 200,
    ) -> WatchSnapshot:
        self._access.authorize(principal, workspace_id, Permission.READ)
        return await self._watch.poll(workspace_id, engagement_id, after=after, limit=limit)


class RemoteControlService:
    def __init__(self, gateway: AutonomousControlGateway, access: AccessPolicy | None = None) -> None:
        self._gateway = gateway
        self._access = access or AccessPolicy()

    async def control(
        self,
        principal: Principal,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        operation: AutonomousControl,
    ) -> str:
        self._access.authorize(principal, workspace_id, Permission.CONTROL)
        return await self._gateway.control(workspace_id, engagement_id, operation)


class RemoteWorkerService:
    def __init__(self, workers: WorkerRegistry, access: AccessPolicy | None = None) -> None:
        self._workers = workers
        self._access = access or AccessPolicy()

    async def enroll(
        self,
        principal: Principal,
        name: str,
        workspace_ids: tuple[WorkspaceId, ...],
        capabilities: tuple[str, ...],
    ) -> WorkerRegistration:
        for workspace_id in workspace_ids:
            self._access.authorize(principal, workspace_id, Permission.EXECUTE)
        return await self._workers.enroll(
            name,
            workspace_ids,
            capabilities,
            actor=principal.subject,
            correlation_id=uuid4(),
        )

    async def heartbeat(
        self,
        principal: Principal,
        workspace_id: WorkspaceId,
        worker_id: WorkerId,
        expected_version: int,
    ) -> WorkerRegistration:
        self._access.authorize(principal, workspace_id, Permission.EXECUTE)
        return await self._workers.heartbeat(
            workspace_id,
            worker_id,
            expected_version,
            actor=principal.subject,
            correlation_id=uuid4(),
        )
