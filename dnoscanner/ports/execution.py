from __future__ import annotations

from enum import StrEnum
from typing import Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from dnoscanner.domain.budget import Usage
from dnoscanner.domain.engagement import Scope
from dnoscanner.domain.execution import Action
from dnoscanner.domain.ids import ObservationId, WorkspaceId


class ExecutorOutcome(StrEnum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    UNKNOWN = "unknown"


class ResolvedEndpoint(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    ip: str
    port: int
    family: int


class ExecutionContext(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    workspace_id: WorkspaceId
    correlation_id: UUID
    scope: Scope
    causation_id: UUID | None = None


class ExecutorResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    outcome: ExecutorOutcome
    actual: Usage = Usage()
    receipt: str = ""
    observation_id: ObservationId | None = None
    reason: str | None = None
    resolved_addresses: tuple[ResolvedEndpoint, ...] = ()


class ActionExecutor(Protocol):
    async def execute(
        self,
        action: Action,
        attempt: int,
        context: ExecutionContext | None = None,
    ) -> ExecutorResult: ...
