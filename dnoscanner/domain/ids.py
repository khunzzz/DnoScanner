from __future__ import annotations

from typing import NewType
from uuid import UUID, uuid4

WorkspaceId = NewType("WorkspaceId", UUID)
EngagementId = NewType("EngagementId", UUID)
GoalId = NewType("GoalId", UUID)
AssetId = NewType("AssetId", UUID)
HypothesisId = NewType("HypothesisId", UUID)
IntentId = NewType("IntentId", UUID)
ActionId = NewType("ActionId", UUID)
ObservationId = NewType("ObservationId", UUID)
ArtifactId = NewType("ArtifactId", UUID)
EvidenceId = NewType("EvidenceId", UUID)
FindingId = NewType("FindingId", UUID)
ApprovalId = NewType("ApprovalId", UUID)
BudgetId = NewType("BudgetId", UUID)
ReservationId = NewType("ReservationId", UUID)
ExecutionId = NewType("ExecutionId", UUID)
GraphNodeId = NewType("GraphNodeId", UUID)
GraphEdgeId = NewType("GraphEdgeId", UUID)
CoverageId = NewType("CoverageId", UUID)
PlanningId = NewType("PlanningId", UUID)
VerificationId = NewType("VerificationId", UUID)
SessionId = NewType("SessionId", UUID)
RequestTemplateId = NewType("RequestTemplateId", UUID)
TrafficExchangeId = NewType("TrafficExchangeId", UUID)
ImportId = NewType("ImportId", UUID)
TaskId = NewType("TaskId", UUID)
BriefId = NewType("BriefId", UUID)
ResearchTaskId = NewType("ResearchTaskId", UUID)
DomainPackId = NewType("DomainPackId", UUID)
InvariantId = NewType("InvariantId", UUID)
KnowledgeSourceId = NewType("KnowledgeSourceId", UUID)
DocumentId = NewType("DocumentId", UUID)
IdentityId = NewType("IdentityId", UUID)


def new_id() -> UUID:
    return uuid4()
