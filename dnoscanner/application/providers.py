from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from dnoscanner.config import ProviderConfig
from dnoscanner.contracts.context import ContextSection
from dnoscanner.domain.common import Fingerprint
from dnoscanner.domain.ids import EngagementId, new_id
from dnoscanner.ports.agents import AgentRuntime, PlanningContext


class ProviderCapabilityReport(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    provider: str
    model: str
    structured_output: bool = True
    tools: bool = True
    remote_data_allowed: bool
    probe_executed: bool = False
    success: bool | None = None
    failure: str | None = None
    duration_ms: int = Field(0, ge=0)


async def probe_provider(runtime: AgentRuntime, config: ProviderConfig) -> ProviderCapabilityReport:
    prompt = '## operator_goals\n["Return an empty proposal without actions"]'
    context_hash = Fingerprint.create("dnoscanner.provider.probe.v1", prompt)
    proposal = await runtime.plan(
        PlanningContext(
            engagement_id=EngagementId(new_id()),
            state_hash=context_hash,
            goals=(),
            coverage=(),
            hypotheses=(),
            active_intents=(),
            operator_constraints=("Return an empty proposal without actions",),
            sections=(
                ContextSection(name="operator_goals", content_json='["Return an empty proposal without actions"]'),
            ),
            context_hash=context_hash,
            token_estimate=len(prompt.encode("utf-8")) // 4 + 1,
        )
    )
    return ProviderCapabilityReport(
        provider=config.kind.value,
        model=config.model,
        remote_data_allowed=config.allow_target_data,
        probe_executed=True,
        success=proposal.failure is None,
        failure=proposal.failure.value if proposal.failure is not None else None,
        duration_ms=proposal.telemetry.duration_ms if proposal.telemetry is not None else 0,
    )
