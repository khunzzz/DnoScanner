from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from dnoscanner.application.errors import AggregateNotFound
from dnoscanner.application.observations import ObservationService
from dnoscanner.application.unit_of_work import UnitOfWork
from dnoscanner.contracts.events import EventEnvelope
from dnoscanner.domain.business import BusinessInvariant, DomainPack
from dnoscanner.domain.common import deterministic_id
from dnoscanner.domain.coverage import CoverageRecord, CoverageState, WorkflowCoverageCell
from dnoscanner.domain.execution import Observation
from dnoscanner.domain.graphs import (
    DomainGraph,
    GraphDelta,
    GraphEdge,
    GraphKind,
    GraphNode,
    Provenance,
    ProvenanceStatus,
)
from dnoscanner.domain.ids import (
    CoverageId,
    DomainPackId,
    EngagementId,
    EvidenceId,
    GraphEdgeId,
    GraphNodeId,
    InvariantId,
    WorkspaceId,
)
from dnoscanner.ports.clock import Clock


class DomainPackResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    pack: DomainPack
    duplicate: bool


class DomainPackService:
    def __init__(
        self,
        uow_factory: Callable[[], UnitOfWork],
        observations: ObservationService,
        clock: Clock,
    ) -> None:
        self._uow_factory = uow_factory
        self._observations = observations
        self._clock = clock

    async def install(
        self,
        workspace_id: WorkspaceId,
        pack: DomainPack,
        *,
        actor: str,
        correlation_id: UUID,
    ) -> DomainPackResult:
        pack_id = DomainPackId(
            deterministic_id(
                "dnoscanner.domain_pack.v1",
                (str(pack.engagement_id), pack.name, pack.pack_version),
            )
        )
        pack = replace(pack, id=pack_id)
        async with self._uow_factory() as uow:
            if await uow.engagements.get(workspace_id, pack.engagement_id) is None:
                raise AggregateNotFound("engagement", pack.engagement_id)
            existing = await uow.domain_packs.get(workspace_id, pack_id)
            if existing is not None:
                return DomainPackResult(pack=existing, duplicate=True)
            await uow.domain_packs.add(workspace_id, pack)
            provenance = Provenance(
                f"domain_pack:{pack.name}@{pack.pack_version}",
                ProvenanceStatus.OPERATOR_INPUT,
                pack.created_at,
            )
            delta = self._graph_delta(pack, provenance)
            await self._coverage(uow, workspace_id, pack)
            observation = Observation.create(
                pack.engagement_id,
                None,
                "import.domain_pack",
                f"Domain pack {pack.name}@{pack.pack_version} adds {len(pack.transitions)} transitions and {len(pack.invariants)} invariants",
                observed_at=self._clock.now(),
            )
            await self._observations.record_in_transaction(
                uow,
                workspace_id,
                observation,
                business_delta=delta,
                actor=actor,
                correlation_id=correlation_id,
            )
            await uow.events.append(
                workspace_id,
                EventEnvelope.create(
                    event_type="domain_pack.installed",
                    schema_version=1,
                    occurred_at=self._clock.now(),
                    workspace_id=workspace_id,
                    engagement_id=pack.engagement_id,
                    aggregate_type="domain_pack",
                    aggregate_id=pack.id,
                    aggregate_version=pack.version,
                    actor=actor,
                    correlation_id=correlation_id,
                    payload={
                        "name": pack.name,
                        "pack_version": pack.pack_version,
                        "transitions": len(pack.transitions),
                        "invariants": len(pack.invariants),
                    },
                ),
            )
            await uow.commit()
        return DomainPackResult(pack=pack, duplicate=False)

    async def assess(
        self,
        workspace_id: WorkspaceId,
        pack_id: DomainPackId,
        invariant_id: InvariantId,
        status: str,
        evidence_ids: tuple[EvidenceId, ...],
        *,
        actor: str,
        correlation_id: UUID,
    ) -> BusinessInvariant:
        async with self._uow_factory() as uow:
            pack = await uow.domain_packs.get(workspace_id, pack_id)
            if pack is None:
                raise AggregateNotFound("domain_pack", pack_id)
            invariant = next((item for item in pack.invariants if item.id == invariant_id), None)
            if invariant is None:
                raise AggregateNotFound("invariant", invariant_id)
            assessed = invariant.assess(status, evidence_ids)
            if assessed == invariant:
                return assessed
            invariants = tuple(item if item.id != invariant_id else assessed for item in pack.invariants)
            await uow.domain_packs.save(
                workspace_id, replace(pack, invariants=invariants, version=pack.version + 1), pack.version
            )
            provenance = Provenance(
                "verification.invariant",
                ProvenanceStatus.CONFIRMED if status == "confirmed" else ProvenanceStatus.OBSERVED,
                self._clock.now(),
                evidence_ids,
            )
            assessment = GraphNode.create(
                pack.engagement_id,
                "invariant_assessment",
                f"assessment:{invariant_id}:{status}",
                {"status": status, "workflow": invariant.workflow},
                provenance,
            )
            observation = Observation.create(
                pack.engagement_id,
                None,
                "operator.invariant",
                f"Invariant {invariant_id} assessed as {status}",
                evidence_ids,
                observed_at=self._clock.now(),
            )
            coverage = await self._find_coverage(uow, workspace_id, pack, invariant)
            await self._observations.record_in_transaction(
                uow,
                workspace_id,
                observation,
                business_delta=GraphDelta(nodes=(assessment,)),
                coverage_id=coverage.id if coverage is not None else None,
                actor=actor,
                correlation_id=correlation_id,
            )
            await uow.events.append(
                workspace_id,
                EventEnvelope.create(
                    event_type="invariant.assessed",
                    schema_version=1,
                    occurred_at=self._clock.now(),
                    workspace_id=workspace_id,
                    engagement_id=pack.engagement_id,
                    aggregate_type="domain_pack",
                    aggregate_id=pack.id,
                    aggregate_version=pack.version + 1,
                    actor=actor,
                    correlation_id=correlation_id,
                    payload={"invariant_id": str(invariant_id), "status": status},
                ),
            )
            await uow.commit()
        return assessed

    async def _coverage(self, uow: UnitOfWork, workspace_id: WorkspaceId, pack: DomainPack) -> None:
        existing = await uow.coverage.list(workspace_id, pack.engagement_id)
        for transition in pack.transitions:
            for invariant_id in transition.invariant_ids:
                cell = WorkflowCoverageCell(transition.workflow, transition.name, transition.actor, str(invariant_id))
                if any(item.cell == cell for item in existing):
                    continue
                coverage = CoverageRecord(
                    CoverageId(
                        deterministic_id(
                            "dnoscanner.workflow.coverage.v1", (str(pack.id), transition.name, str(invariant_id))
                        )
                    ),
                    pack.engagement_id,
                    cell,
                    CoverageState.UNEXPLORED,
                )
                await uow.coverage.add(workspace_id, coverage)

    def _graph_delta(self, pack: DomainPack, provenance: Provenance) -> GraphDelta:
        nodes: dict[GraphNodeId, GraphNode] = {}
        edges: dict[GraphEdgeId, GraphEdge] = {}

        def add_node(kind: str, key: str, attributes: dict[str, object]) -> GraphNodeId:
            node_id = GraphNodeId(deterministic_id("dnoscanner.bpg.node.v1", (str(pack.id), kind, key)))
            node = GraphNode.create(pack.engagement_id, kind, key, attributes, provenance)
            nodes.setdefault(
                node_id,
                GraphNode(node_id, node.engagement_id, node.kind, node.natural_key, node.attributes, node.provenance),
            )
            return node_id

        def add_edge(kind: str, source: GraphNodeId, target: GraphNodeId) -> None:
            if source == target:
                return
            edge_id = GraphEdgeId(
                deterministic_id("dnoscanner.bpg.edge.v1", (str(pack.id), kind, str(source), str(target)))
            )
            edge = GraphEdge.create(pack.engagement_id, kind, source, target, {}, provenance)
            edges[edge_id] = GraphEdge(
                edge_id,
                edge.engagement_id,
                edge.kind,
                edge.from_node_id,
                edge.to_node_id,
                edge.attributes,
                edge.provenance,
            )

        for invariant in pack.invariants:
            actor = add_node("actor", f"actor:{invariant.actor}", {"role": invariant.actor})
            resource = add_node("resource", f"resource:{invariant.resource}", {"name": invariant.resource})
            workflow = add_node("workflow", f"workflow:{invariant.workflow}", {"name": invariant.workflow})
            invariant_node = add_node(
                "invariant",
                f"invariant:{invariant.id}",
                {"statement": invariant.statement, "status": invariant.status, "workflow": invariant.workflow},
            )
            add_edge("checks", invariant_node, resource)
            add_edge("applies_to", invariant_node, actor)
            add_edge("belongs_to", invariant_node, workflow)
        for transition in pack.transitions:
            workflow = add_node("workflow", f"workflow:{transition.workflow}", {"name": transition.workflow})
            actor = add_node("actor", f"actor:{transition.actor}", {"role": transition.actor})
            source = add_node(
                "state", f"state:{transition.workflow}:{transition.from_state}", {"name": transition.from_state}
            )
            target = add_node(
                "state", f"state:{transition.workflow}:{transition.to_state}", {"name": transition.to_state}
            )
            transition_node = add_node(
                "transition",
                f"transition:{transition.workflow}:{transition.name}",
                {"action": transition.action, "workflow": transition.workflow},
            )
            add_edge("has_transition", workflow, transition_node)
            add_edge("performed_by", transition_node, actor)
            add_edge("from", transition_node, source)
            add_edge("to", transition_node, target)
            for invariant_id in transition.invariant_ids:
                invariant_node_id = add_node("invariant", f"invariant:{invariant_id}", {"status": "assumed"})
                add_edge("checked_by", transition_node, invariant_node_id)
        return GraphDelta(nodes=tuple(nodes.values()), edges=tuple(edges.values()))

    @staticmethod
    async def _find_coverage(
        uow: UnitOfWork,
        workspace_id: WorkspaceId,
        pack: DomainPack,
        invariant: BusinessInvariant,
    ) -> CoverageRecord | None:
        records = await uow.coverage.list(workspace_id, pack.engagement_id)
        for record in records:
            cell = record.cell
            if isinstance(cell, WorkflowCoverageCell) and cell.invariant == str(invariant.id):
                return record
        return None

    async def get(self, workspace_id: WorkspaceId, pack_id: DomainPackId) -> DomainPack:
        async with self._uow_factory() as uow:
            pack = await uow.domain_packs.get(workspace_id, pack_id)
            await uow.commit()
        if pack is None:
            raise AggregateNotFound("domain_pack", pack_id)
        return pack

    async def graph(self, workspace_id: WorkspaceId, engagement_id: EngagementId) -> DomainGraph | None:
        async with self._uow_factory() as uow:
            graph = await uow.graphs.get(workspace_id, engagement_id, GraphKind.BUSINESS_PROCESS)
            await uow.commit()
        return graph
