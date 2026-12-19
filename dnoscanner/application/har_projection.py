from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime

from dnoscanner.domain.common import deterministic_id
from dnoscanner.domain.engagement import Origin
from dnoscanner.domain.execution import Observation
from dnoscanner.domain.graphs import GraphDelta, GraphEdge, GraphNode, Provenance, ProvenanceStatus
from dnoscanner.domain.ids import AssetId, EngagementId, EvidenceId, GraphEdgeId, GraphNodeId, ObservationId


@dataclass(frozen=True, slots=True)
class HarProjection:
    asset_id: AssetId
    observation: Observation
    delta: GraphDelta


def project_har_entry(
    engagement_id: EngagementId,
    origin: Origin,
    path: str,
    method: str,
    evidence_id: EvidenceId,
    observed_at: datetime,
    *,
    in_scope: bool,
    source_hash: str,
    index: int,
    status_code: int,
) -> HarProjection:
    asset_id = AssetId(deterministic_id("dnoscanner.asset.v1", (str(engagement_id), origin.key)))
    provenance = Provenance("import.har", ProvenanceStatus.OBSERVED, observed_at, (evidence_id,))
    asset = _identified_node(
        GraphNode.create(
            engagement_id,
            "asset",
            f"origin:{origin.key}",
            {"origin": origin.key, "in_scope": in_scope},
            provenance,
        ),
        GraphNodeId(asset_id),
    )
    endpoint = _identified_node(
        GraphNode.create(
            engagement_id,
            "endpoint",
            f"endpoint:{origin.key}{path}",
            {"origin": origin.key, "path": path},
            provenance,
        ),
        GraphNodeId(deterministic_id("dnoscanner.endpoint.v1", (str(engagement_id), origin.key, path))),
    )
    operation = _identified_node(
        GraphNode.create(
            engagement_id,
            "operation",
            f"operation:{origin.key}{path}:{method}",
            {"origin": origin.key, "path": path, "method": method},
            provenance,
        ),
        GraphNodeId(deterministic_id("dnoscanner.operation.v1", (str(engagement_id), origin.key, path, method))),
    )
    edges = tuple(
        _identified_edge(engagement_id, edge)
        for edge in (
            GraphEdge.create(engagement_id, "has_endpoint", asset.id, endpoint.id, {}, provenance),
            GraphEdge.create(engagement_id, "supports", endpoint.id, operation.id, {}, provenance),
        )
    )
    observation = Observation(
        id=ObservationId(deterministic_id("dnoscanner.har.observation.v1", (str(engagement_id), source_hash, index))),
        engagement_id=engagement_id,
        action_id=None,
        source="import.har",
        observed_at=observed_at,
        evidence_ids=(evidence_id,),
        summary=f"HAR {method} {path} returned {status_code}; in_scope={in_scope}",
    )
    return HarProjection(
        asset_id=asset_id,
        observation=observation,
        delta=GraphDelta(nodes=(asset, endpoint, operation), edges=edges),
    )


def _identified_node(node: GraphNode, identifier: GraphNodeId) -> GraphNode:
    return replace(node, id=identifier)


def _identified_edge(engagement_id: EngagementId, edge: GraphEdge) -> GraphEdge:
    identifier = GraphEdgeId(
        deterministic_id(
            "dnoscanner.edge.v1",
            (str(engagement_id), edge.kind, str(edge.from_node_id), str(edge.to_node_id)),
        )
    )
    return replace(edge, id=identifier)
