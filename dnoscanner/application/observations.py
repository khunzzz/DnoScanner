from __future__ import annotations

from collections.abc import Callable
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from dnoscanner.application.errors import AggregateNotFound
from dnoscanner.application.unit_of_work import UnitOfWork
from dnoscanner.contracts.events import EventEnvelope
from dnoscanner.domain.common import Fingerprint
from dnoscanner.domain.coverage import CoverageRecord, ObservationBounds
from dnoscanner.domain.execution import Observation
from dnoscanner.domain.graphs import (
    DomainGraph,
    GraphDelta,
    GraphKind,
    GraphNode,
    Provenance,
    ProvenanceStatus,
)
from dnoscanner.domain.ids import AssetId, CoverageId, EngagementId, PlanningId, WorkspaceId
from dnoscanner.domain.planning import PlanningState
from dnoscanner.ports.clock import Clock


class ObservationResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    observation: Observation
    graph: DomainGraph
    coverage: CoverageRecord | None
    planning: PlanningState | None


class ObservationService:
    def __init__(self, uow_factory: Callable[[], UnitOfWork], clock: Clock) -> None:
        self._uow_factory = uow_factory
        self._clock = clock

    async def record(
        self,
        workspace_id: WorkspaceId,
        observation: Observation,
        *,
        anchor_asset_id: AssetId | None = None,
        coverage_id: CoverageId | None = None,
        planning_id: PlanningId | None = None,
        action_fingerprint: Fingerprint | None = None,
        failed: bool = False,
        polling: bool = False,
        asset_delta: GraphDelta | None = None,
        exploration_delta: GraphDelta | None = None,
        business_delta: GraphDelta | None = None,
        actor: str,
        correlation_id: UUID,
    ) -> ObservationResult:
        async with self._uow_factory() as uow:
            result = await self.record_in_transaction(
                uow,
                workspace_id,
                observation,
                anchor_asset_id=anchor_asset_id,
                coverage_id=coverage_id,
                planning_id=planning_id,
                action_fingerprint=action_fingerprint,
                failed=failed,
                polling=polling,
                asset_delta=asset_delta,
                exploration_delta=exploration_delta,
                business_delta=business_delta,
                actor=actor,
                correlation_id=correlation_id,
            )
            await uow.commit()
        return result

    async def record_in_transaction(
        self,
        uow: UnitOfWork,
        workspace_id: WorkspaceId,
        observation: Observation,
        *,
        anchor_asset_id: AssetId | None = None,
        coverage_id: CoverageId | None = None,
        planning_id: PlanningId | None = None,
        action_fingerprint: Fingerprint | None = None,
        failed: bool = False,
        polling: bool = False,
        asset_delta: GraphDelta | None = None,
        exploration_delta: GraphDelta | None = None,
        business_delta: GraphDelta | None = None,
        actor: str,
        correlation_id: UUID,
    ) -> ObservationResult:
        now = self._clock.now()
        if await uow.observations.get(workspace_id, observation.id) is not None:
            existing_coverage = await uow.coverage.get(workspace_id, coverage_id) if coverage_id is not None else None
            existing_planning = await uow.planning.get(workspace_id, planning_id) if planning_id is not None else None
            graph = await uow.graphs.get(workspace_id, observation.engagement_id, GraphKind.EXPLORATION)
            if graph is None:
                raise AggregateNotFound("graph", observation.engagement_id)
            return ObservationResult(
                observation=observation,
                graph=graph,
                coverage=existing_coverage,
                planning=existing_planning,
            )

        status = ProvenanceStatus.OBSERVED if observation.evidence_ids else ProvenanceStatus.INFERRED
        provenance = Provenance(observation.source, status, observation.observed_at, observation.evidence_ids)
        node = GraphNode.create(
            observation.engagement_id,
            "fact",
            f"observation:{observation.id}",
            {"summary": observation.summary},
            provenance,
        )
        if asset_delta is not None:
            await self._merge_graph(uow, workspace_id, observation.engagement_id, GraphKind.ASSET, asset_delta)
        if business_delta is not None:
            await self._merge_graph(
                uow, workspace_id, observation.engagement_id, GraphKind.BUSINESS_PROCESS, business_delta
            )
        graph = await self._merge_graph(
            uow,
            workspace_id,
            observation.engagement_id,
            GraphKind.EXPLORATION,
            exploration_delta or GraphDelta(),
        )
        previous_graph_version = graph.version
        graph = graph.put_node(node)
        if anchor_asset_id is not None:
            graph = graph.anchor(node.id, anchor_asset_id)
        if graph.version != previous_graph_version:
            await uow.graphs.save(workspace_id, graph, previous_graph_version)

        coverage = None
        if coverage_id is not None:
            coverage = await uow.coverage.get(workspace_id, coverage_id)
            if coverage is None:
                raise AggregateNotFound("coverage", coverage_id)
            if coverage.engagement_id != observation.engagement_id:
                raise ValueError("Coverage belongs to another engagement")
            previous_version = coverage.version
            coverage = coverage.cover(
                observation.evidence_ids,
                ObservationBounds(observation.observed_at, observation.observed_at),
            )
            await uow.coverage.save(workspace_id, coverage, previous_version)

        planning = None
        if planning_id is not None:
            planning = await uow.planning.get(workspace_id, planning_id)
            if planning is None:
                raise AggregateNotFound("planning", planning_id)
            if planning.engagement_id != observation.engagement_id:
                raise ValueError("Planning state belongs to another engagement")
            if action_fingerprint is None:
                raise ValueError("Action fingerprint is required for anti-stagnation")
            previous_version = planning.version
            planning = planning.record_execution(action_fingerprint, failed=failed, polling=polling, now=now)
            await uow.planning.save(workspace_id, planning, previous_version)

        await uow.observations.add(workspace_id, observation)
        await uow.events.append(
            workspace_id,
            EventEnvelope.create(
                event_type="observation.recorded",
                schema_version=1,
                occurred_at=now,
                workspace_id=workspace_id,
                engagement_id=observation.engagement_id,
                aggregate_type="observation",
                aggregate_id=observation.id,
                aggregate_version=1,
                actor=actor,
                correlation_id=correlation_id,
                payload={
                    "evidence_count": len(observation.evidence_ids),
                    "coverage_id": str(coverage_id) if coverage_id is not None else None,
                },
            ),
        )
        return ObservationResult(observation=observation, graph=graph, coverage=coverage, planning=planning)

    async def _merge_graph(
        self,
        uow: UnitOfWork,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        kind: GraphKind,
        delta: GraphDelta,
    ) -> DomainGraph:
        graph = await uow.graphs.get(workspace_id, engagement_id, kind)
        is_new = graph is None
        graph = graph or DomainGraph(engagement_id, kind)
        previous_version = graph.version
        for node in delta.nodes:
            graph = graph.put_node(node)
        for edge in delta.edges:
            graph = graph.put_edge(edge)
        if is_new:
            await uow.graphs.add(workspace_id, graph)
        elif graph.version != previous_version:
            await uow.graphs.save(workspace_id, graph, previous_version)
        return graph
