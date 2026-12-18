from __future__ import annotations

from pydantic import BaseModel, ConfigDict

from dnoscanner.application.planning import PlanningResult
from dnoscanner.ports.freehand import FreehandResult


class AgentEvaluationReport(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    freehand_model: str
    planning_model: str
    freehand_tokens: int
    planning_tokens: int
    token_delta: int
    freehand_duration_ms: int
    planning_duration_ms: int
    duration_delta_ms: int
    freehand_cost_minor: int
    planning_cost_minor: int
    freehand_actions: int
    planning_accepted_intents: int
    freehand_completion_requested: bool
    planning_completion: str
    freehand_evidence_count: int


def compare_agent_modes(freehand: FreehandResult, planning: PlanningResult) -> AgentEvaluationReport:
    planning_telemetry = planning.telemetry
    planning_tokens = 0
    planning_duration = 0
    planning_cost = 0
    planning_model = "unknown"
    if planning_telemetry is not None:
        planning_tokens = planning_telemetry.input_tokens + planning_telemetry.output_tokens
        planning_duration = planning_telemetry.duration_ms
        planning_cost = planning_telemetry.cost_minor
        planning_model = planning_telemetry.model_id
    freehand_tokens = freehand.telemetry.input_tokens + freehand.telemetry.output_tokens
    return AgentEvaluationReport(
        freehand_model=freehand.model_id,
        planning_model=planning_model,
        freehand_tokens=freehand_tokens,
        planning_tokens=planning_tokens,
        token_delta=freehand_tokens - planning_tokens,
        freehand_duration_ms=freehand.telemetry.duration_ms,
        planning_duration_ms=planning_duration,
        duration_delta_ms=freehand.telemetry.duration_ms - planning_duration,
        freehand_cost_minor=freehand.telemetry.cost_minor,
        planning_cost_minor=planning_cost,
        freehand_actions=freehand.actions,
        planning_accepted_intents=len(planning.accepted_intent_ids),
        freehand_completion_requested=freehand.response.completion_requested,
        planning_completion=planning.decision.status.value,
        freehand_evidence_count=len(freehand.evidence_ids),
    )
