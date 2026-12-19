from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import replace
from datetime import timedelta
from uuid import UUID

from dnoscanner.application.errors import AggregateNotFound
from dnoscanner.application.evidence import EvidenceService
from dnoscanner.application.unit_of_work import UnitOfWork
from dnoscanner.contracts.events import EventEnvelope
from dnoscanner.domain.evidence import EvidenceRole
from dnoscanner.domain.ids import EngagementId, OOBInteractionId, WorkspaceId
from dnoscanner.domain.oob import OOBInteraction, OOBKind, OOBStatus
from dnoscanner.ports.clock import Clock


class OOBService:
    def __init__(
        self,
        uow_factory: Callable[[], UnitOfWork],
        evidence: EvidenceService,
        clock: Clock,
    ) -> None:
        self._uow_factory = uow_factory
        self._evidence = evidence
        self._clock = clock

    async def register(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        kind: OOBKind,
        *,
        ttl_seconds: int = 300,
        actor: str,
        correlation_id: UUID,
    ) -> OOBInteraction:
        if not 1 <= ttl_seconds <= 86_400:
            raise ValueError("OOB TTL must be between 1 and 86400 seconds")
        now = self._clock.now()
        interaction = OOBInteraction.pending(
            engagement_id,
            kind,
            expires_at=now + timedelta(seconds=ttl_seconds),
            created_at=now,
        )
        async with self._uow_factory() as uow:
            engagement = await uow.engagements.get(workspace_id, engagement_id)
            if engagement is None:
                raise AggregateNotFound("engagement", engagement_id)
            interaction = replace(interaction, scope_version=engagement.scope.version)
            await uow.oob_interactions.add(workspace_id, interaction)
            await self._event(uow, workspace_id, interaction, "oob.interaction_created", actor, correlation_id)
            await uow.commit()
        return interaction

    async def record(
        self,
        workspace_id: WorkspaceId,
        interaction_id: OOBInteractionId,
        payload: bytes,
        *,
        source: str,
        actor: str,
        correlation_id: UUID,
    ) -> OOBInteraction:
        now = self._clock.now()
        interaction = await self.get(workspace_id, interaction_id)
        if interaction.status == OOBStatus.RECEIVED:
            return interaction
        evidence = await self._evidence.prepare(
            interaction.engagement_id,
            payload,
            "application/octet-stream",
            "oob",
            EvidenceRole.CONTEXT,
            f"oob.{interaction.kind.value}",
            source_action_id=None,
            asset_ids=(),
            scope_version=interaction.scope_version,
            target_build="unknown",
            session_version="unknown",
            acl=("sensitive", "oob"),
        )
        async with self._uow_factory() as uow:
            current = await uow.oob_interactions.get(workspace_id, interaction_id)
            if current is None:
                raise AggregateNotFound("oob_interaction", interaction_id)
            if current.status == OOBStatus.RECEIVED:
                await uow.commit()
                return current
            await self._evidence.persist(uow, workspace_id, evidence, actor=actor, correlation_id=correlation_id)
            updated = current.receive(evidence.id, now, source)
            await uow.oob_interactions.save(workspace_id, updated, current.version)
            await self._event(uow, workspace_id, updated, "oob.received", actor, correlation_id)
            await uow.commit()
        return updated

    async def get(self, workspace_id: WorkspaceId, interaction_id: OOBInteractionId) -> OOBInteraction:
        async with self._uow_factory() as uow:
            interaction = await uow.oob_interactions.get(workspace_id, interaction_id)
            await uow.commit()
        if interaction is None:
            raise AggregateNotFound("oob_interaction", interaction_id)
        return interaction

    async def wait(
        self,
        workspace_id: WorkspaceId,
        interaction_id: OOBInteractionId,
        *,
        timeout_seconds: float = 30,
    ) -> OOBInteraction:
        deadline = asyncio.get_running_loop().time() + timeout_seconds
        while True:
            interaction = await self.get(workspace_id, interaction_id)
            if interaction.status == OOBStatus.RECEIVED:
                return interaction
            if asyncio.get_running_loop().time() >= deadline:
                raise TimeoutError("OOB interaction was not received before timeout")
            await asyncio.sleep(0.05)

    @staticmethod
    async def _event(
        uow: UnitOfWork,
        workspace_id: WorkspaceId,
        interaction: OOBInteraction,
        event_type: str,
        actor: str,
        correlation_id: UUID,
    ) -> None:
        now = interaction.received_at or interaction.created_at
        await uow.events.append(
            workspace_id,
            EventEnvelope.create(
                event_type=event_type,
                schema_version=1,
                occurred_at=now,
                workspace_id=workspace_id,
                engagement_id=interaction.engagement_id,
                aggregate_type="oob_interaction",
                aggregate_id=interaction.id,
                aggregate_version=interaction.version,
                actor=actor,
                correlation_id=correlation_id,
                payload={
                    "kind": interaction.kind.value,
                    "status": interaction.status.value,
                    "source": interaction.source,
                },
            ),
        )
