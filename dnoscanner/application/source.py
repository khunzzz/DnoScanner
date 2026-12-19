from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from uuid import UUID

from dnoscanner.application.errors import AggregateNotFound
from dnoscanner.application.evidence import EvidenceService
from dnoscanner.application.unit_of_work import UnitOfWork
from dnoscanner.contracts.events import EventEnvelope
from dnoscanner.contracts.source import SourceImportResult
from dnoscanner.domain.common import Fingerprint, deterministic_id
from dnoscanner.domain.evidence import EvidenceRole
from dnoscanner.domain.ids import EngagementId, EvidenceId, SourceSnapshotId, WorkspaceId
from dnoscanner.domain.source import SourceSnapshot
from dnoscanner.ports.clock import Clock
from dnoscanner.ports.source import SourceAnalyzer, SourceProvider


class SourceService:
    def __init__(
        self,
        uow_factory: Callable[[], UnitOfWork],
        provider: SourceProvider,
        analyzer: SourceAnalyzer,
        evidence: EvidenceService,
        clock: Clock,
    ) -> None:
        self._uow_factory = uow_factory
        self._provider = provider
        self._analyzer = analyzer
        self._evidence = evidence
        self._clock = clock

    async def import_directory(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        root: Path,
        *,
        role: str,
        actor: str,
        correlation_id: UUID,
    ) -> SourceImportResult:
        archive = await self._provider.snapshot(root)
        content_hash = Fingerprint.for_bytes(archive.payload)
        source_uri = (await asyncio.to_thread(root.resolve)).as_uri()
        snapshot_id = SourceSnapshotId(
            deterministic_id("dnoscanner.source.snapshot.v1", (str(engagement_id), source_uri, content_hash.value))
        )
        evidence_id = EvidenceId(deterministic_id("dnoscanner.source.evidence.v1", str(snapshot_id)))
        now = self._clock.now()
        async with self._uow_factory() as uow:
            engagement = await uow.engagements.get(workspace_id, engagement_id)
            if engagement is None:
                raise AggregateNotFound("engagement", engagement_id)
            existing = await uow.source_snapshots.list(workspace_id, engagement_id)
            duplicate = next(
                (
                    item
                    for item in existing
                    if item.content_hash == content_hash.value and item.source_uri == source_uri
                ),
                None,
            )
            if duplicate is not None:
                await uow.commit()
                return SourceImportResult(
                    snapshot=duplicate, analysis=self._analyzer.analyze(archive.payload), duplicate=True
                )
            evidence = await self._evidence.prepare(
                engagement_id,
                archive.payload,
                "application/zip",
                role,
                EvidenceRole.CONTEXT,
                "source.local-directory",
                source_action_id=None,
                asset_ids=(),
                scope_version=engagement.scope.version,
                target_build="unknown",
                session_version="unknown",
                acl=("sensitive", role),
                evidence_id=evidence_id,
            )
            snapshot = SourceSnapshot.create(
                engagement_id,
                source_uri,
                evidence_id,
                archive.file_count,
                content_hash.value,
                now,
                snapshot_id=snapshot_id,
            )
            analysis = self._analyzer.analyze(archive.payload)
            await self._evidence.persist(uow, workspace_id, evidence, actor=actor, correlation_id=correlation_id)
            await uow.source_snapshots.add(workspace_id, snapshot)
            await uow.events.append(
                workspace_id,
                EventEnvelope.create(
                    event_type="source.snapshot_created",
                    schema_version=1,
                    occurred_at=now,
                    workspace_id=workspace_id,
                    engagement_id=engagement_id,
                    aggregate_type="source_snapshot",
                    aggregate_id=snapshot.id,
                    aggregate_version=1,
                    actor=actor,
                    correlation_id=correlation_id,
                    payload={
                        "file_count": archive.file_count,
                        "routes": len(analysis.routes),
                        "calls": len(analysis.calls),
                        "source_hash": content_hash.value,
                    },
                ),
            )
            await uow.commit()
        return SourceImportResult(snapshot=snapshot, analysis=analysis)
