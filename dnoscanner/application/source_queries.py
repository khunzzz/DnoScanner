from __future__ import annotations

import asyncio
from collections.abc import Callable

from dnoscanner.application.errors import AggregateNotFound
from dnoscanner.application.unit_of_work import UnitOfWork
from dnoscanner.contracts.source import CallFact, DataFlowFact, RouteFact, SourceAnalysis, SymbolFact
from dnoscanner.domain.ids import EngagementId, SourceSnapshotId, WorkspaceId
from dnoscanner.ports.artifacts import ArtifactStore
from dnoscanner.ports.source import SourceAnalyzer


class SourceQueryService:
    def __init__(
        self,
        uow_factory: Callable[[], UnitOfWork],
        artifacts: ArtifactStore,
        analyzer: SourceAnalyzer,
    ) -> None:
        self._uow_factory = uow_factory
        self._artifacts = artifacts
        self._analyzer = analyzer

    async def symbols(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        snapshot_id: SourceSnapshotId,
        *,
        role: str,
        query: str = "",
    ) -> tuple[SymbolFact, ...]:
        analysis = await self._analysis(workspace_id, engagement_id, snapshot_id, role)
        normalized = query.casefold()
        return tuple(item for item in analysis.symbols if normalized in item.name.casefold())

    async def routes(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        snapshot_id: SourceSnapshotId,
        *,
        role: str,
        query: str = "",
        method: str | None = None,
    ) -> tuple[RouteFact, ...]:
        analysis = await self._analysis(workspace_id, engagement_id, snapshot_id, role)
        normalized = query.casefold()
        return tuple(
            item
            for item in analysis.routes
            if (method is None or item.method == method.upper())
            and (normalized in item.path.casefold() or normalized in item.handler.casefold())
        )

    async def calls(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        snapshot_id: SourceSnapshotId,
        *,
        role: str,
        query: str = "",
    ) -> tuple[CallFact, ...]:
        analysis = await self._analysis(workspace_id, engagement_id, snapshot_id, role)
        normalized = query.casefold()
        return tuple(
            item
            for item in analysis.calls
            if normalized in item.caller.casefold() or normalized in item.callee.casefold()
        )

    async def dataflows(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        snapshot_id: SourceSnapshotId,
        *,
        role: str,
        query: str = "",
    ) -> tuple[DataFlowFact, ...]:
        analysis = await self._analysis(workspace_id, engagement_id, snapshot_id, role)
        normalized = query.casefold()
        return tuple(
            item
            for item in analysis.dataflows
            if normalized in item.source.casefold()
            or normalized in item.sink.casefold()
            or normalized in item.variable.casefold()
        )

    async def _analysis(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        snapshot_id: SourceSnapshotId,
        role: str,
    ) -> SourceAnalysis:
        async with self._uow_factory() as uow:
            snapshot = await uow.source_snapshots.get(workspace_id, snapshot_id)
            if snapshot is None or snapshot.engagement_id != engagement_id:
                raise AggregateNotFound("source_snapshot", snapshot_id)
            evidence = await uow.evidence.get(workspace_id, snapshot.evidence_id)
            await uow.commit()
        if evidence is None or evidence.engagement_id != engagement_id:
            raise AggregateNotFound("evidence", snapshot.evidence_id)
        if role not in evidence.artifact.acl:
            raise PermissionError("Source snapshot access denied")
        payload = await self._artifacts.get(evidence.artifact)
        return await asyncio.to_thread(self._analyzer.analyze, payload)
