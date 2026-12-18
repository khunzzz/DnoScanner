from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from uuid import UUID

from dnoscanner.application.errors import AggregateNotFound
from dnoscanner.application.unit_of_work import UnitOfWork
from dnoscanner.contracts.events import EventEnvelope
from dnoscanner.domain.engagement import Engagement, Goal, Scope, Workspace
from dnoscanner.domain.ids import EngagementId, WorkspaceId
from dnoscanner.ports.clock import Clock


class EngagementService:
    def __init__(self, uow_factory: Callable[[], UnitOfWork], clock: Clock) -> None:
        self._uow_factory = uow_factory
        self._clock = clock

    async def get(self, workspace_id: WorkspaceId, engagement_id: EngagementId) -> Engagement:
        async with self._uow_factory() as uow:
            engagement = await uow.engagements.get(workspace_id, engagement_id)
            await uow.commit()
        if engagement is None:
            raise AggregateNotFound("engagement", engagement_id)
        return engagement

    async def create_workspace(self, name: str, *, actor: str, correlation_id: UUID) -> Workspace:
        workspace = Workspace.create(name)
        async with self._uow_factory() as uow:
            await uow.workspaces.add(workspace.id, workspace)
            await uow.events.append(
                workspace.id,
                self._event(
                    event_type="workspace.created",
                    workspace_id=workspace.id,
                    aggregate=workspace,
                    aggregate_type="workspace",
                    actor=actor,
                    correlation_id=correlation_id,
                    payload={"name": workspace.name},
                ),
            )
            await uow.commit()
        return workspace

    async def create_engagement(
        self,
        workspace_id: WorkspaceId,
        name: str,
        scope: Scope,
        goals: tuple[Goal, ...],
        *,
        actor: str,
        correlation_id: UUID,
    ) -> Engagement:
        now = self._clock.now()
        engagement = Engagement.create(workspace_id, name, scope, created_at=now).with_goals(goals, now)
        async with self._uow_factory() as uow:
            workspace = await uow.workspaces.get(workspace_id, workspace_id)
            if workspace is None:
                raise AggregateNotFound("workspace", workspace_id)
            if workspace.archived:
                raise ValueError("Cannot create an engagement in an archived workspace")
            await uow.engagements.add(workspace_id, engagement)
            await uow.events.append(
                workspace_id,
                self._event(
                    event_type="engagement.created",
                    workspace_id=workspace_id,
                    aggregate=engagement,
                    aggregate_type="engagement",
                    actor=actor,
                    correlation_id=correlation_id,
                    payload={"name": engagement.name, "scope_version": scope.version},
                ),
            )
            await uow.commit()
        return engagement

    async def mark_ready(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        expected_version: int,
        *,
        actor: str,
        correlation_id: UUID,
    ) -> Engagement:
        return await self._transition(
            workspace_id,
            engagement_id,
            expected_version,
            event_type="engagement.readied",
            actor=actor,
            correlation_id=correlation_id,
            operation=lambda engagement, now: engagement.mark_ready(now),
        )

    async def start(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        expected_version: int,
        *,
        actor: str,
        correlation_id: UUID,
    ) -> Engagement:
        return await self._transition(
            workspace_id,
            engagement_id,
            expected_version,
            event_type="engagement.started",
            actor=actor,
            correlation_id=correlation_id,
            operation=lambda engagement, now: engagement.start(now),
        )

    async def _transition(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        expected_version: int,
        *,
        event_type: str,
        actor: str,
        correlation_id: UUID,
        operation: Callable[[Engagement, datetime], Engagement],
    ) -> Engagement:
        now = self._clock.now()
        async with self._uow_factory() as uow:
            current = await uow.engagements.get(workspace_id, engagement_id)
            if current is None:
                raise AggregateNotFound("engagement", engagement_id)
            updated = operation(current, now)
            await uow.engagements.save(workspace_id, updated, expected_version)
            await uow.events.append(
                workspace_id,
                self._event(
                    event_type=event_type,
                    workspace_id=workspace_id,
                    aggregate=updated,
                    aggregate_type="engagement",
                    actor=actor,
                    correlation_id=correlation_id,
                    engagement_id=engagement_id,
                    payload={"state": updated.state.value},
                ),
            )
            await uow.commit()
        return updated

    def _event(
        self,
        *,
        event_type: str,
        workspace_id: UUID,
        aggregate: Workspace | Engagement,
        aggregate_type: str,
        actor: str,
        correlation_id: UUID,
        payload: dict[str, object],
        engagement_id: UUID | None = None,
    ) -> EventEnvelope:
        if isinstance(aggregate, Engagement):
            engagement_id = aggregate.id
        return EventEnvelope.create(
            event_type=event_type,
            schema_version=1,
            occurred_at=self._clock.now(),
            workspace_id=workspace_id,
            engagement_id=engagement_id,
            aggregate_type=aggregate_type,
            aggregate_id=aggregate.id,
            aggregate_version=aggregate.version,
            actor=actor,
            correlation_id=correlation_id,
            payload=payload,
        )
