from __future__ import annotations

from collections.abc import Callable
from uuid import UUID

from dnoscanner.application.errors import AggregateNotFound
from dnoscanner.application.unit_of_work import UnitOfWork
from dnoscanner.contracts.events import EventEnvelope
from dnoscanner.domain.ids import WorkerId, WorkspaceId
from dnoscanner.domain.worker import WorkerRegistration, WorkerStatus
from dnoscanner.ports.clock import Clock


class WorkerRegistry:
    def __init__(self, uow_factory: Callable[[], UnitOfWork], clock: Clock) -> None:
        self._uow_factory = uow_factory
        self._clock = clock

    async def enroll(
        self,
        name: str,
        workspaces: tuple[WorkspaceId, ...],
        capabilities: tuple[str, ...],
        *,
        actor: str,
        correlation_id: UUID,
    ) -> WorkerRegistration:
        now = self._clock.now()
        worker = WorkerRegistration.enroll(name, workspaces, capabilities, now)
        async with self._uow_factory() as uow:
            for workspace_id in workspaces:
                workspace = await uow.workspaces.get(workspace_id, workspace_id)
                if workspace is None or workspace.archived:
                    raise AggregateNotFound("workspace", workspace_id)
            await uow.workers.add(workspaces[0], worker)
            await self._event(uow, workspaces[0], worker, "worker.enrolled", actor, correlation_id)
            await uow.commit()
        return worker

    async def heartbeat(
        self,
        workspace_id: WorkspaceId,
        worker_id: WorkerId,
        expected_version: int,
        *,
        actor: str,
        correlation_id: UUID,
    ) -> WorkerRegistration:
        return await self._change(
            workspace_id,
            worker_id,
            expected_version,
            "worker.heartbeat",
            actor,
            correlation_id,
            lambda worker: worker.heartbeat(self._clock.now()),
        )

    async def drain(
        self,
        workspace_id: WorkspaceId,
        worker_id: WorkerId,
        expected_version: int,
        *,
        actor: str,
        correlation_id: UUID,
    ) -> WorkerRegistration:
        return await self._change(
            workspace_id,
            worker_id,
            expected_version,
            "worker.draining",
            actor,
            correlation_id,
            lambda worker: worker.drain(),
        )

    async def route(self, workspace_id: WorkspaceId, capability: str) -> str | None:
        async with self._uow_factory() as uow:
            workers = await uow.workers.list(workspace_id, workspace_id)
            await uow.commit()
        online = sorted(
            (
                worker
                for worker in workers
                if worker.status == WorkerStatus.ONLINE and capability in worker.capabilities
            ),
            key=lambda worker: (worker.last_heartbeat, str(worker.id)),
            reverse=True,
        )
        return online[0].task_queues[online[0].capabilities.index(capability)] if online else None

    async def expire_offline(
        self,
        workspace_id: WorkspaceId,
        worker_id: WorkerId,
        timeout_seconds: float,
        *,
        actor: str,
        correlation_id: UUID,
    ) -> WorkerRegistration:
        if timeout_seconds <= 0:
            raise ValueError("Worker heartbeat timeout must be positive")
        now = self._clock.now()
        async with self._uow_factory() as uow:
            worker = await uow.workers.get(workspace_id, worker_id)
            if worker is None:
                raise AggregateNotFound("worker", worker_id)
            if (
                worker.status == WorkerStatus.OFFLINE
                or (now - worker.last_heartbeat).total_seconds() <= timeout_seconds
            ):
                await uow.commit()
                return worker
            updated = worker.mark_offline()
            await uow.workers.save(workspace_id, updated, worker.version)
            await self._event(uow, workspace_id, updated, "worker.offline", actor, correlation_id)
            await uow.commit()
        return updated

    async def _change(
        self,
        workspace_id: WorkspaceId,
        worker_id: WorkerId,
        expected_version: int,
        event_type: str,
        actor: str,
        correlation_id: UUID,
        operation: Callable[[WorkerRegistration], WorkerRegistration],
    ) -> WorkerRegistration:
        async with self._uow_factory() as uow:
            worker = await uow.workers.get(workspace_id, worker_id)
            if worker is None:
                raise AggregateNotFound("worker", worker_id)
            updated = operation(worker)
            await uow.workers.save(workspace_id, updated, expected_version)
            await self._event(uow, workspace_id, updated, event_type, actor, correlation_id)
            await uow.commit()
        return updated

    @staticmethod
    async def _event(
        uow: UnitOfWork,
        workspace_id: WorkspaceId,
        worker: WorkerRegistration,
        event_type: str,
        actor: str,
        correlation_id: UUID,
    ) -> None:
        await uow.events.append(
            workspace_id,
            EventEnvelope.create(
                event_type=event_type,
                schema_version=1,
                occurred_at=worker.last_heartbeat,
                workspace_id=workspace_id,
                aggregate_type="worker",
                aggregate_id=worker.id,
                aggregate_version=worker.version,
                actor=actor,
                correlation_id=correlation_id,
                payload={
                    "worker_id": str(worker.id),
                    "status": worker.status.value,
                    "capabilities": list(worker.capabilities),
                    "task_queues": list(worker.task_queues),
                },
            ),
        )
