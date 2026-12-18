from __future__ import annotations

from collections.abc import Callable
from uuid import UUID

from dnoscanner.application.errors import AggregateAlreadyExists
from dnoscanner.application.unit_of_work import UnitOfWork
from dnoscanner.contracts.events import EventEnvelope
from dnoscanner.domain.evidence import Evidence, EvidenceQuote, EvidenceRole
from dnoscanner.domain.ids import ActionId, ArtifactId, AssetId, EngagementId, EvidenceId, WorkspaceId
from dnoscanner.ports.artifacts import ArtifactStore
from dnoscanner.ports.clock import Clock


class EvidenceService:
    def __init__(
        self,
        uow_factory: Callable[[], UnitOfWork],
        artifacts: ArtifactStore,
        clock: Clock,
    ) -> None:
        self._uow_factory = uow_factory
        self._artifacts = artifacts
        self._clock = clock

    async def prepare(
        self,
        engagement_id: EngagementId | None,
        payload: bytes,
        media_type: str,
        role: str,
        evidence_role: EvidenceRole,
        source: str,
        *,
        source_action_id: ActionId | None,
        asset_ids: tuple[AssetId, ...],
        scope_version: int,
        target_build: str,
        session_version: str,
        quote: EvidenceQuote | None = None,
        acl: tuple[str, ...] = (),
        evidence_id: EvidenceId | None = None,
        artifact_id: ArtifactId | None = None,
        redaction_of: EvidenceId | None = None,
    ) -> Evidence:
        now = self._clock.now()
        artifact = await self._artifacts.put(
            engagement_id,
            payload,
            media_type,
            role,
            source_action_id=source_action_id,
            acl=acl,
            artifact_id=artifact_id,
            created_at=now,
        )
        return Evidence.capture(
            artifact,
            evidence_role,
            source,
            quote=quote,
            captured_at=now,
            asset_ids=asset_ids,
            scope_version=scope_version,
            target_build=target_build,
            session_version=session_version,
            evidence_id=evidence_id,
            redaction_of=redaction_of,
        )

    async def persist(
        self,
        uow: UnitOfWork,
        workspace_id: WorkspaceId,
        evidence: Evidence,
        *,
        actor: str,
        correlation_id: UUID,
    ) -> Evidence:
        existing = await uow.evidence.get(workspace_id, evidence.id)
        if existing is not None:
            if (
                existing.artifact.sha256 != evidence.artifact.sha256
                or existing.artifact.size != evidence.artifact.size
                or existing.artifact.media_type != evidence.artifact.media_type
                or existing.role != evidence.role
                or existing.source != evidence.source
                or existing.redaction_of != evidence.redaction_of
                or existing.asset_ids != evidence.asset_ids
            ):
                raise AggregateAlreadyExists("evidence", evidence.id)
            return existing
        existing_artifact = await uow.artifacts.get(workspace_id, evidence.artifact.id)
        if existing_artifact is None:
            await uow.artifacts.add(workspace_id, evidence.artifact)
        elif (
            existing_artifact.sha256 != evidence.artifact.sha256
            or existing_artifact.size != evidence.artifact.size
            or existing_artifact.media_type != evidence.artifact.media_type
            or existing_artifact.role != evidence.artifact.role
        ):
            raise AggregateAlreadyExists("artifact", evidence.artifact.id)
        await uow.evidence.add(workspace_id, evidence)
        await uow.events.append(
            workspace_id,
            EventEnvelope.create(
                event_type="evidence.captured",
                schema_version=1,
                occurred_at=evidence.captured_at,
                workspace_id=workspace_id,
                engagement_id=evidence.engagement_id,
                aggregate_type="evidence",
                aggregate_id=evidence.id,
                aggregate_version=1,
                actor=actor,
                correlation_id=correlation_id,
                payload={
                    "artifact_id": str(evidence.artifact.id),
                    "role": evidence.role.value,
                    "sha256": evidence.artifact.sha256.value,
                },
            ),
        )
        return evidence

    async def capture(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId | None,
        payload: bytes,
        media_type: str,
        role: str,
        evidence_role: EvidenceRole,
        source: str,
        *,
        source_action_id: ActionId | None,
        asset_ids: tuple[AssetId, ...],
        scope_version: int,
        target_build: str,
        session_version: str,
        quote: EvidenceQuote | None = None,
        acl: tuple[str, ...] = (),
        evidence_id: EvidenceId | None = None,
        artifact_id: ArtifactId | None = None,
        redaction_of: EvidenceId | None = None,
        actor: str,
        correlation_id: UUID,
    ) -> Evidence:
        evidence = await self.prepare(
            engagement_id,
            payload,
            media_type,
            role,
            evidence_role,
            source,
            source_action_id=source_action_id,
            asset_ids=asset_ids,
            scope_version=scope_version,
            target_build=target_build,
            session_version=session_version,
            quote=quote,
            acl=acl,
            evidence_id=evidence_id,
            artifact_id=artifact_id,
            redaction_of=redaction_of,
        )
        async with self._uow_factory() as uow:
            result = await self.persist(uow, workspace_id, evidence, actor=actor, correlation_id=correlation_id)
            await uow.commit()
        return result
