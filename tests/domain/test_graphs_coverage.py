from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from pydantic import ValidationError

from dnoscanner.domain.coverage import CoverageRecord, ObservationBounds, WebCoverageCell
from dnoscanner.domain.errors import InvariantViolation
from dnoscanner.domain.graphs import DomainGraph, GraphEdge, GraphKind, GraphNode, Provenance, ProvenanceStatus
from dnoscanner.domain.ids import AssetId, EngagementId, EvidenceId, GraphNodeId, new_id


def test_observed_provenance_requires_evidence(now: datetime) -> None:
    with pytest.raises(ValidationError, match="requires evidence"):
        Provenance("agent", ProvenanceStatus.OBSERVED, now)


def test_exploration_graph_dedup_edges_and_anchors(
    engagement_id: EngagementId,
    asset_id: AssetId,
    evidence_id: EvidenceId,
    now: datetime,
) -> None:
    provenance = Provenance("test", ProvenanceStatus.OBSERVED, now, (evidence_id,))
    graph = DomainGraph(engagement_id, GraphKind.EXPLORATION)
    intent = GraphNode.create(engagement_id, "intent", "intent-1", {"state": "accepted"}, provenance)
    fact = GraphNode.create(engagement_id, "fact", "fact-1", {}, provenance)
    graph = graph.put_node(intent).put_node(fact).put_node(intent)
    edge = GraphEdge.create(engagement_id, "yields", intent.id, fact.id, {}, provenance)
    graph = graph.put_edge(edge).put_edge(edge).anchor(intent.id, asset_id).anchor(intent.id, asset_id)

    assert len(graph.nodes) == 2
    assert len(graph.edges) == 1
    assert graph.anchors == ((intent.id, asset_id),)


def test_edge_requires_existing_endpoints(
    engagement_id: EngagementId,
    evidence_id: EvidenceId,
    now: datetime,
) -> None:
    provenance = Provenance("test", ProvenanceStatus.OBSERVED, now, (evidence_id,))
    edge = GraphEdge.create(engagement_id, "related", GraphNodeId(new_id()), GraphNodeId(new_id()), {}, provenance)

    with pytest.raises(InvariantViolation, match="endpoints"):
        DomainGraph(engagement_id, GraphKind.ASSET).put_edge(edge)


def test_coverage_requires_evidence_and_bounded_observation(
    engagement_id: EngagementId,
    asset_id: AssetId,
    evidence_id: EvidenceId,
    now: datetime,
) -> None:
    cell = WebCoverageCell(asset_id, "/orders/1", "get", "user_a", "authorization")
    record = CoverageRecord.unexplored(engagement_id, cell)

    with pytest.raises(InvariantViolation, match="requires evidence"):
        record.cover((), ObservationBounds(now, now))

    covered = record.cover((evidence_id,), ObservationBounds(now, now + timedelta(seconds=1)))
    assert covered.evidence_ids == (evidence_id,)
    assert covered.bounds is not None
    assert covered.version == 2
