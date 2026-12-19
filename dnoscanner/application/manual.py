from __future__ import annotations

from collections.abc import Callable
from uuid import UUID

from dnoscanner.application.errors import AggregateNotFound
from dnoscanner.application.replay import ReplayService, ReplaySubmission
from dnoscanner.application.unit_of_work import UnitOfWork
from dnoscanner.contracts.events import EventEnvelope
from dnoscanner.contracts.manual import RequestEdit
from dnoscanner.contracts.protocols import ProtocolKind
from dnoscanner.contracts.traffic import ReplayMode, RequestTemplate
from dnoscanner.domain.common import deterministic_id
from dnoscanner.domain.ids import (
    BudgetId,
    EngagementId,
    InterceptId,
    RequestTemplateId,
    WorkspaceId,
)
from dnoscanner.domain.manual import InterceptedRequest, InterceptState
from dnoscanner.ports.clock import Clock


class InterceptService:
    def __init__(
        self,
        uow_factory: Callable[[], UnitOfWork],
        replay: ReplayService,
        clock: Clock,
    ) -> None:
        self._uow_factory = uow_factory
        self._replay = replay
        self._clock = clock

    async def hold(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        template_id: RequestTemplateId,
        *,
        actor: str,
        correlation_id: UUID,
    ) -> InterceptedRequest:
        now = self._clock.now()
        intercepted = InterceptedRequest.hold(engagement_id, template_id, now)
        async with self._uow_factory() as uow:
            await self._template(uow, workspace_id, engagement_id, template_id)
            await uow.intercepts.add(workspace_id, intercepted)
            await self._event(uow, workspace_id, intercepted, "intercept.held", actor, correlation_id)
            await uow.commit()
        return intercepted

    async def get(self, workspace_id: WorkspaceId, intercept_id: InterceptId) -> InterceptedRequest:
        async with self._uow_factory() as uow:
            intercepted = await uow.intercepts.get(workspace_id, intercept_id)
            await uow.commit()
        if intercepted is None:
            raise AggregateNotFound("intercept", intercept_id)
        return intercepted

    async def modify(
        self,
        workspace_id: WorkspaceId,
        intercept_id: InterceptId,
        edit: RequestEdit,
        *,
        actor: str,
        correlation_id: UUID,
    ) -> InterceptedRequest:
        now = self._clock.now()
        async with self._uow_factory() as uow:
            intercepted = await self._intercept(uow, workspace_id, intercept_id)
            current = await self._template(
                uow, workspace_id, intercepted.engagement_id, intercepted.current_template_id
            )
            dropped = {name.lower() for name in edit.drop_headers}
            replacements = {header.name.lower(): header for header in edit.set_headers}
            headers = tuple(
                replacements.pop(header.name.lower(), header)
                for header in current.headers
                if header.name.lower() not in dropped
            )
            headers = (*headers, *replacements.values())
            if edit.body is not None and edit.body.artifact.engagement_id != intercepted.engagement_id:
                raise ValueError("Edited body artifact belongs to another engagement")
            template_id = RequestTemplateId(
                deterministic_id(
                    "dnoscanner.intercept.template.v1",
                    (str(intercepted.id), intercepted.version, edit.model_dump_json()),
                )
            )
            body = current.body
            if edit.clear_body:
                body = None
            elif edit.body is not None:
                body = edit.body
                if await uow.artifacts.get(workspace_id, body.artifact.id) is None:
                    await uow.artifacts.add(workspace_id, body.artifact)
            template = RequestTemplate.model_validate(
                {
                    **current.model_dump(mode="python"),
                    "id": template_id,
                    "method": edit.method or current.method,
                    "path": edit.path or current.path,
                    "query": current.query if edit.query is None else edit.query,
                    "headers": headers,
                    "body": body,
                    "created_at": now,
                }
            )
            updated = intercepted.modified(template_id, now)
            await uow.request_templates.add(workspace_id, template)
            await uow.intercepts.save(workspace_id, updated, intercepted.version)
            await self._event(uow, workspace_id, updated, "intercept.modified", actor, correlation_id)
            await uow.commit()
        return updated

    async def forward(
        self,
        workspace_id: WorkspaceId,
        intercept_id: InterceptId,
        budget_id: BudgetId,
        *,
        role: str,
        replay_mode: ReplayMode = ReplayMode.PROOF,
        protocol: ProtocolKind = ProtocolKind.HTTP1,
        noise_profile: str = "normal",
        requires_approval: bool = False,
        actor: str,
        correlation_id: UUID,
    ) -> ReplaySubmission:
        async with self._uow_factory() as uow:
            intercepted = await self._intercept(uow, workspace_id, intercept_id)
            if intercepted.state == InterceptState.DROPPED:
                raise ValueError("Dropped request cannot be forwarded")
            if intercepted.state == InterceptState.HELD:
                updated = intercepted.forwarded(self._clock.now())
                await uow.intercepts.save(workspace_id, updated, intercepted.version)
                await self._event(uow, workspace_id, updated, "intercept.forwarded", actor, correlation_id)
                intercepted = updated
            await uow.commit()
        return await self._replay.create(
            workspace_id,
            intercepted.engagement_id,
            intercepted.current_template_id,
            budget_id,
            role=role,
            replay_mode=replay_mode,
            idempotency_key=f"intercept-{intercepted.id}",
            noise_profile=noise_profile,
            protocol=protocol,
            requires_approval=requires_approval,
            actor=actor,
            correlation_id=correlation_id,
        )

    async def drop(
        self,
        workspace_id: WorkspaceId,
        intercept_id: InterceptId,
        *,
        actor: str,
        correlation_id: UUID,
    ) -> InterceptedRequest:
        async with self._uow_factory() as uow:
            intercepted = await self._intercept(uow, workspace_id, intercept_id)
            if intercepted.state == InterceptState.DROPPED:
                await uow.commit()
                return intercepted
            updated = intercepted.drop(self._clock.now())
            await uow.intercepts.save(workspace_id, updated, intercepted.version)
            await self._event(uow, workspace_id, updated, "intercept.dropped", actor, correlation_id)
            await uow.commit()
        return updated

    @staticmethod
    async def _intercept(uow: UnitOfWork, workspace_id: WorkspaceId, intercept_id: InterceptId) -> InterceptedRequest:
        intercepted = await uow.intercepts.get(workspace_id, intercept_id)
        if intercepted is None:
            raise AggregateNotFound("intercept", intercept_id)
        return intercepted

    @staticmethod
    async def _template(
        uow: UnitOfWork,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        template_id: RequestTemplateId,
    ) -> RequestTemplate:
        template = await uow.request_templates.get(workspace_id, template_id)
        if template is None or template.engagement_id != engagement_id:
            raise AggregateNotFound("request_template", template_id)
        return template

    @staticmethod
    async def _event(
        uow: UnitOfWork,
        workspace_id: WorkspaceId,
        intercepted: InterceptedRequest,
        event_type: str,
        actor: str,
        correlation_id: UUID,
    ) -> None:
        await uow.events.append(
            workspace_id,
            EventEnvelope.create(
                event_type=event_type,
                schema_version=1,
                occurred_at=intercepted.updated_at,
                workspace_id=workspace_id,
                engagement_id=intercepted.engagement_id,
                aggregate_type="intercept",
                aggregate_id=intercepted.id,
                aggregate_version=intercepted.version,
                actor=actor,
                correlation_id=correlation_id,
                payload={
                    "state": intercepted.state.value,
                    "original_template_id": str(intercepted.original_template_id),
                    "current_template_id": str(intercepted.current_template_id),
                },
            ),
        )
