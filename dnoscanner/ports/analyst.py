from __future__ import annotations

from typing import Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from dnoscanner.contracts.context import LLMCallTelemetry
from dnoscanner.domain.brief import AbuseCase, ResearchTask, Unknown
from dnoscanner.ports.agents import PlanningContext


class ResearchTaskProposal(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    statement: str
    priority: int = Field(ge=1, le=100)
    asset_ids: tuple[UUID, ...]
    rationale: str


class AnalystProposal(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    business_summary: str
    critical_operations: tuple[str, ...] = ()
    roles: tuple[str, ...] = ()
    high_value_assets: tuple[UUID, ...] = ()
    abuse_cases: tuple[AbuseCase, ...] = ()
    unknowns: tuple[Unknown, ...] = ()
    research_queue: tuple[ResearchTaskProposal, ...] = ()
    model_id: str = "unknown"
    telemetry: LLMCallTelemetry | None = None


class AnalystResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    business_summary: str
    critical_operations: tuple[str, ...] = ()
    roles: tuple[str, ...] = ()
    high_value_assets: tuple[UUID, ...] = ()
    abuse_cases: tuple[AbuseCase, ...] = ()
    unknowns: tuple[Unknown, ...] = ()
    research_queue: tuple[ResearchTask, ...] = ()
    model_id: str = "unknown"
    telemetry: LLMCallTelemetry | None = None


class AnalystExecutionError(RuntimeError):
    def __init__(self, failure_kind: str, reason: str, telemetry: LLMCallTelemetry | None = None) -> None:
        self.failure_kind = failure_kind
        self.reason = reason
        self.telemetry = telemetry
        super().__init__(f"Analyst LLM failed ({failure_kind}): {reason}")


class AnalystRuntime(Protocol):
    async def analyze(self, context: PlanningContext) -> AnalystResult: ...
