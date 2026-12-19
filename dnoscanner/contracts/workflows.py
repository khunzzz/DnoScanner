from __future__ import annotations

from enum import StrEnum
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from dnoscanner.domain.budget import Usage
from dnoscanner.domain.common import Fingerprint
from dnoscanner.domain.engagement import EngagementState, Origin, TcpTarget
from dnoscanner.domain.execution import Action
from dnoscanner.domain.ids import ApprovalId, BudgetId, EngagementId, ExecutionId, IntentId, VerificationId, WorkspaceId
from dnoscanner.domain.ledger import ExecutionState
from dnoscanner.domain.planning import CompletionStatus
from dnoscanner.domain.verification import VerificationProfile


class IntentWorkflowInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    workspace_id: WorkspaceId
    engagement_id: EngagementId
    action: Action
    budget_id: BudgetId
    budget_version: int = Field(ge=1)
    estimate: Usage
    origin: Origin | None = None
    tcp_target: TcpTarget | None = None
    requires_approval: bool = False
    approval_timeout_seconds: int = Field(300, ge=1, le=86_400)
    approval_ttl_seconds: int = Field(300, ge=1, le=86_400)
    actor: str = "system"


class IntentWorkflowStatus(BaseModel):
    model_config = ConfigDict(frozen=True)

    state: ExecutionState | None = None
    execution_id: ExecutionId | None = None
    approval_id: ApprovalId | None = None
    paused: bool = False
    aborted: bool = False


class IntentWorkflowResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    execution_id: ExecutionId
    state: ExecutionState
    reason: str | None = None


class AutonomousControl(StrEnum):
    PAUSE = "pause"
    RESUME = "resume"
    ABORT = "abort"


class CommandState(StrEnum):
    ACCEPTED = "accepted"
    APPLIED = "applied"
    COMPLETED = "completed"


class CommandReceipt(BaseModel):
    model_config = ConfigDict(frozen=True)

    command_id: UUID
    state: CommandState
    detail: str


class EngagementWorkflowInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    workspace_id: WorkspaceId
    engagement_id: EngagementId
    completed_intents: int = Field(0, ge=0)
    failed_intents: int = Field(0, ge=0)
    unknown_intents: int = Field(0, ge=0)
    generation_events: int = Field(0, ge=0)
    generation: int = Field(1, ge=1)


class EngagementWorkflowStatus(BaseModel):
    model_config = ConfigDict(frozen=True)

    state: EngagementState
    pending_intents: int
    child_states: dict[str, str]
    paused: bool
    generation: int


class EngagementWorkflowResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    state: EngagementState
    completed_intents: int
    failed_intents: int
    unknown_intents: int
    generation: int


class VerificationWorkflowInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    workspace_id: WorkspaceId
    run_id: VerificationId
    expected_run_version: int = Field(ge=1)
    profile: VerificationProfile
    actor: str = "verifier"


class AutonomousRoundResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    status: CompletionStatus
    submissions: tuple[IntentWorkflowInput, ...] = ()
    verifications: tuple[VerificationWorkflowInput, ...] = ()
    planner_called: bool
    state_hash: Fingerprint
    reason: str = ""


class AutonomousWorkflowInput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    workspace_id: WorkspaceId
    engagement_id: EngagementId
    budget_id: BudgetId | None = None
    round_interval_seconds: int = Field(5, ge=1, le=3600)
    max_rounds: int = Field(100, ge=1, le=10_000)
    generation: int = Field(1, ge=1)


class IntentCompletion(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    intent_id: IntentId
    state: ExecutionState


class AutonomousWorkflowStatus(BaseModel):
    model_config = ConfigDict(frozen=True)

    rounds: int = 0
    completed_intents: int = 0
    failed_intents: int = 0
    completed_verifications: int = 0
    confirmed_findings: int = 0
    paused: bool = False
    aborted: bool = False
    state: CompletionStatus = CompletionStatus.IN_PROGRESS
