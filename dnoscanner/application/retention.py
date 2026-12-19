from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from uuid import UUID

from dnoscanner.application.unit_of_work import UnitOfWork
from dnoscanner.contracts.events import EventEnvelope
from dnoscanner.contracts.lifecycle import RetentionResult, RetentionRule
from dnoscanner.domain.evidence import EvidenceRole
from dnoscanner.domain.ids import EngagementId, WorkspaceId
from dnoscanner.domain.lifecycle import CleanupRecord, CleanupState
from dnoscanner.ports.artifacts import ArtifactStore, RetainedArtifactStore
from dnoscanner.ports.clock import Clock


class RetentionService:
    def __init__(
        self,
        uow_factory: Callable[[], UnitOfWork],
        artifacts: ArtifactStore,
        clock: Clock,
    ) -> None:
        self._uow_factory = uow_factory
        self._artifacts = artifacts
        self._clock = clock

    async def apply(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        rules: tuple[RetentionRule, ...],
        *,
        actor: str,
        correlation_id: UUID,
    ) -> RetentionResult:
        if not isinstance(self._artifacts, RetainedArtifactStore):
            raise RuntimeError("Artifact store does not support retention cleanup")
        by_role: dict[str, int] = {}
        for rule in rules:
            if rule.artifact_role in by_role:
                raise ValueError("Retention artifact roles must be unique")
            by_role[rule.artifact_role] = rule.retention_seconds
        async with self._uow_factory() as uow:
            evidence_items = await uow.evidence.list(workspace_id, engagement_id)
            findings = await uow.findings.list(workspace_id, engagement_id)
            await uow.commit()
        finding_evidence = {use.evidence_id for finding in findings for use in finding.evidence}
        planned = deleted = failed = retained = shared = 0
        for evidence in evidence_items:
            artifact = evidence.artifact
            ttl = by_role.get(artifact.role)
            if ttl is None or evidence.id in finding_evidence or evidence.role != EvidenceRole.CONTEXT:
                retained += 1
                continue
            if artifact.created_at + timedelta(seconds=ttl) > self._clock.now():
                retained += 1
                continue
            cleanup = CleanupRecord.plan(engagement_id, artifact.id, artifact.sha256, artifact.role, self._clock.now())
            async with self._uow_factory() as uow:
                references = await uow.artifacts.list_by_hash(artifact.sha256)
                if len(references) != 1 or references[0].id != artifact.id:
                    shared += 1
                    await uow.commit()
                    continue
                existing = await uow.cleanups.get(workspace_id, cleanup.id)
                if existing is not None and existing.state == CleanupState.DELETED:
                    await uow.commit()
                    continue
                cleanup = existing or cleanup
                if existing is None:
                    await uow.cleanups.add(workspace_id, cleanup)
                    await self._event(uow, workspace_id, cleanup, "cleanup.planned", actor, correlation_id)
                await uow.commit()
            planned += 1
            try:
                await self._artifacts.delete(artifact)
                result = cleanup.deleted(self._clock.now())
                event_type = "cleanup.deleted"
            except Exception as exc:
                result = cleanup.failed(type(exc).__name__, self._clock.now())
                event_type = "cleanup.failed"
            async with self._uow_factory() as uow:
                await uow.cleanups.save(workspace_id, result, cleanup.version)
                await self._event(uow, workspace_id, result, event_type, actor, correlation_id)
                await uow.commit()
            if result.state == CleanupState.DELETED:
                deleted += 1
            else:
                failed += 1
        return RetentionResult(
            planned=planned,
            deleted=deleted,
            failed=failed,
            retained=retained,
            shared=shared,
        )

    @staticmethod
    async def _event(
        uow: UnitOfWork,
        workspace_id: WorkspaceId,
        cleanup: CleanupRecord,
        event_type: str,
        actor: str,
        correlation_id: UUID,
    ) -> None:
        await uow.events.append(
            workspace_id,
            EventEnvelope.create(
                event_type=event_type,
                schema_version=1,
                occurred_at=cleanup.updated_at,
                workspace_id=workspace_id,
                engagement_id=cleanup.engagement_id,
                aggregate_type="cleanup",
                aggregate_id=cleanup.id,
                aggregate_version=cleanup.version,
                actor=actor,
                correlation_id=correlation_id,
                payload={
                    "artifact_id": str(cleanup.artifact_id),
                    "artifact_role": cleanup.artifact_role,
                    "content_hash": cleanup.content_hash.value,
                    "state": cleanup.state.value,
                    "failure": cleanup.failure,
                },
            ),
        )
