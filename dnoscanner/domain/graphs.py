from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic.dataclasses import dataclass

from .common import immutable_attributes, require_text, require_utc
from .errors import InvariantViolation
from .ids import AssetId, EngagementId, EvidenceId, GraphEdgeId, GraphNodeId, new_id


class GraphKind(StrEnum):
    ASSET = "asset"
    EXPLORATION = "exploration"
    BUSINESS_PROCESS = "business_process"


class ProvenanceStatus(StrEnum):
    OBSERVED = "observed"
    INFERRED = "inferred"
    ASSUMED = "assumed"
    CONFIRMED = "confirmed"
    OPERATOR_INPUT = "operator_input"
    THIRD_PARTY_CLAIM = "third_party_claim"


@dataclass(frozen=True, slots=True)
class Provenance:
    source: str
    status: ProvenanceStatus
    observed_at: datetime
    evidence_ids: tuple[EvidenceId, ...] = ()
    confidence: float = 1.0

    def __post_init__(self) -> None:
        require_text(self.source, "provenance source")
        require_utc(self.observed_at, "provenance time")
        if not 0.0 <= self.confidence <= 1.0:
            raise InvariantViolation("Provenance confidence must be between 0 and 1")
        if self.status in {ProvenanceStatus.OBSERVED, ProvenanceStatus.CONFIRMED} and not self.evidence_ids:
            raise InvariantViolation(f"{self.status} provenance requires evidence")
        if len(set(self.evidence_ids)) != len(self.evidence_ids):
            raise InvariantViolation("Provenance evidence must be unique")


@dataclass(frozen=True, slots=True)
class GraphNode:
    id: GraphNodeId
    engagement_id: EngagementId
    kind: str
    natural_key: str
    attributes: tuple[tuple[str, str], ...]
    provenance: Provenance

    def __post_init__(self) -> None:
        require_text(self.kind, "node kind")
        require_text(self.natural_key, "node natural key")
        keys = [key for key, _ in self.attributes]
        if len(set(keys)) != len(keys) or keys != sorted(keys):
            raise InvariantViolation("Node attributes must be sorted and unique")

    @classmethod
    def create(
        cls,
        engagement_id: EngagementId,
        kind: str,
        natural_key: str,
        attributes: dict[str, Any],
        provenance: Provenance,
    ) -> GraphNode:
        return cls(
            GraphNodeId(new_id()),
            engagement_id,
            kind,
            natural_key,
            immutable_attributes(attributes),
            provenance,
        )

    @property
    def asset_id(self) -> AssetId | None:
        if self.kind != "asset":
            return None
        return AssetId(self.id)


@dataclass(frozen=True, slots=True)
class GraphEdge:
    id: GraphEdgeId
    engagement_id: EngagementId
    kind: str
    from_node_id: GraphNodeId
    to_node_id: GraphNodeId
    attributes: tuple[tuple[str, str], ...]
    provenance: Provenance

    def __post_init__(self) -> None:
        require_text(self.kind, "edge kind")
        if self.from_node_id == self.to_node_id:
            raise InvariantViolation("Self-referencing edges are not allowed")
        keys = [key for key, _ in self.attributes]
        if len(set(keys)) != len(keys) or keys != sorted(keys):
            raise InvariantViolation("Edge attributes must be sorted and unique")

    @classmethod
    def create(
        cls,
        engagement_id: EngagementId,
        kind: str,
        from_node_id: GraphNodeId,
        to_node_id: GraphNodeId,
        attributes: dict[str, Any],
        provenance: Provenance,
    ) -> GraphEdge:
        return cls(
            GraphEdgeId(new_id()),
            engagement_id,
            kind,
            from_node_id,
            to_node_id,
            immutable_attributes(attributes),
            provenance,
        )


@dataclass(frozen=True, slots=True)
class GraphDelta:
    nodes: tuple[GraphNode, ...] = ()
    edges: tuple[GraphEdge, ...] = ()


@dataclass(frozen=True, slots=True)
class DomainGraph:
    engagement_id: EngagementId
    kind: GraphKind
    nodes: tuple[GraphNode, ...] = ()
    edges: tuple[GraphEdge, ...] = ()
    anchors: tuple[tuple[GraphNodeId, AssetId], ...] = ()
    version: int = 1

    def __post_init__(self) -> None:
        if self.version < 1:
            raise InvariantViolation("Graph version must be positive")
        node_ids = {node.id for node in self.nodes}
        if len(node_ids) != len(self.nodes):
            raise InvariantViolation("Graph nodes must be unique")
        natural_keys = {(node.kind, node.natural_key) for node in self.nodes}
        if len(natural_keys) != len(self.nodes):
            raise InvariantViolation("Graph natural keys must be unique")
        if any(node.engagement_id != self.engagement_id for node in self.nodes):
            raise InvariantViolation("Graph nodes must belong to the graph engagement")
        if any(edge.from_node_id not in node_ids or edge.to_node_id not in node_ids for edge in self.edges):
            raise InvariantViolation("Graph edges must reference existing nodes")
        if len({edge.id for edge in self.edges}) != len(self.edges):
            raise InvariantViolation("Graph edges must be unique")
        if self.kind != GraphKind.EXPLORATION and self.anchors:
            raise InvariantViolation("Only exploration graphs support asset anchors")

    def put_node(self, node: GraphNode) -> DomainGraph:
        self._assert_engagement(node.engagement_id)
        for existing in self.nodes:
            if existing.id == node.id or (existing.kind, existing.natural_key) == (node.kind, node.natural_key):
                if existing.id != node.id or existing.attributes != node.attributes:
                    raise InvariantViolation("A node with the same identity already exists with different content")
                return self
        return replace(self, nodes=(*self.nodes, node), version=self.version + 1)

    def put_edge(self, edge: GraphEdge) -> DomainGraph:
        self._assert_engagement(edge.engagement_id)
        node_ids = {node.id for node in self.nodes}
        if edge.from_node_id not in node_ids or edge.to_node_id not in node_ids:
            raise InvariantViolation("Edge endpoints must exist before the edge is added")
        for existing in self.edges:
            same_relation = (
                existing.kind == edge.kind
                and existing.from_node_id == edge.from_node_id
                and existing.to_node_id == edge.to_node_id
            )
            if existing.id == edge.id or same_relation:
                if (
                    existing.id != edge.id
                    or existing.attributes != edge.attributes
                    or existing.from_node_id != edge.from_node_id
                    or existing.to_node_id != edge.to_node_id
                ):
                    raise InvariantViolation("An edge with the same identity already exists with different content")
                return self
        return replace(self, edges=(*self.edges, edge), version=self.version + 1)

    def anchor(self, node_id: GraphNodeId, asset_id: AssetId) -> DomainGraph:
        if self.kind != GraphKind.EXPLORATION:
            raise InvariantViolation("Only exploration nodes can be anchored to assets")
        if node_id not in {node.id for node in self.nodes}:
            raise InvariantViolation("Anchored exploration node must exist")
        value = (node_id, asset_id)
        if value in self.anchors:
            return self
        return replace(self, anchors=(*self.anchors, value), version=self.version + 1)

    def node(self, node_id: GraphNodeId) -> GraphNode:
        for node in self.nodes:
            if node.id == node_id:
                return node
        raise KeyError(node_id)

    def _assert_engagement(self, engagement_id: EngagementId) -> None:
        if engagement_id != self.engagement_id:
            raise InvariantViolation("Cannot mix engagements in one graph")
