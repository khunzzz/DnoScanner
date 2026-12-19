from __future__ import annotations

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from dnoscanner.domain.budget import Usage
from dnoscanner.domain.engagement import EngagementState
from dnoscanner.domain.ids import ActionId, EngagementId, WorkspaceId


class WatchModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class WatchEvent(WatchModel):
    sequence: int = Field(gt=0)
    event_id: UUID
    event_type: str
    occurred_at: datetime
    actor: str
    summary: str
    details: dict[str, object] = Field(default_factory=dict)


class TrafficView(WatchModel):
    sequence: int = Field(gt=0)
    exchange_id: UUID
    occurred_at: datetime
    method: str
    origin: str
    path: str
    status_code: int | None = None
    role: str
    duration_ms: int = Field(ge=0)


class ApprovalView(WatchModel):
    action_id: ActionId
    execution_id: UUID
    updated_at: datetime


class BudgetView(WatchModel):
    budget_id: UUID
    limits: Usage
    reserved: Usage
    settled: Usage


class WatchSnapshot(WatchModel):
    workspace_id: WorkspaceId
    engagement_id: EngagementId
    engagement_name: str
    state: EngagementState
    version: int = Field(ge=1)
    cursor: int = Field(ge=0)
    events: tuple[WatchEvent, ...] = ()
    traffic: tuple[TrafficView, ...] = ()
    pending_approvals: tuple[ApprovalView, ...] = ()
    budgets: tuple[BudgetView, ...] = ()
    active_intents: int = Field(0, ge=0)
    findings: int = Field(0, ge=0)
    coverage_gaps: int = Field(0, ge=0)
