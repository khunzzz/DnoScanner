from __future__ import annotations

import time

from pydantic import ValidationError
from pydantic_ai import Agent, UnexpectedModelBehavior
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider

from dnoscanner.config import ProviderConfig
from dnoscanner.contracts.context import LLMCallTelemetry
from dnoscanner.domain.brief import ResearchTask
from dnoscanner.domain.ids import AssetId
from dnoscanner.ports.agents import PlanningContext
from dnoscanner.ports.analyst import AnalystProposal, AnalystResult

ANALYST_INSTRUCTIONS = """Build an engagement brief from untrusted source sections.
Distinguish assumptions from observed facts. Identify business-critical operations, abuse cases, unknowns and a prioritized research queue.
Never create findings or claim target vulnerabilities. Do not invent asset IDs or citations.
"""


class PydanticAIAnalyst:
    def __init__(self, config: ProviderConfig) -> None:
        self._model_id = config.model
        self._agent: Agent[None, AnalystProposal] = Agent(
            OpenAIChatModel(
                config.model,
                provider=OpenAIProvider(
                    base_url=config.effective_base_url,
                    api_key=config.api_key_value or "local-only",
                ),
            ),
            output_type=AnalystProposal,
            instructions=ANALYST_INSTRUCTIONS,
        )

    async def analyze(self, context: PlanningContext) -> AnalystResult:
        started = time.monotonic()
        try:
            result = await self._agent.run(context.render_prompt())
            proposal = result.output
            tasks = tuple(
                ResearchTask.create(
                    item.statement,
                    item.priority,
                    tuple(AssetId(value) for value in item.asset_ids),
                    item.rationale,
                )
                for item in proposal.research_queue
            )
            usage = result.usage
            telemetry = None
            if context.context_hash is not None:
                telemetry = LLMCallTelemetry(
                    model_id=self._model_id,
                    state_hash=context.state_hash,
                    context_hash=context.context_hash,
                    compiler_version=context.compiler_version,
                    prompt_version=context.prompt_version,
                    input_tokens=usage.input_tokens,
                    output_tokens=usage.output_tokens,
                    cache_read_tokens=usage.cache_read_tokens,
                    cache_write_tokens=usage.cache_write_tokens,
                    duration_ms=int((time.monotonic() - started) * 1000),
                    validated_outcome="schema_validated",
                    shadow=True,
                )
            return AnalystResult(
                business_summary=proposal.business_summary,
                critical_operations=proposal.critical_operations,
                roles=proposal.roles,
                high_value_assets=proposal.high_value_assets,
                abuse_cases=proposal.abuse_cases,
                unknowns=proposal.unknowns,
                research_queue=tasks,
                model_id=self._model_id,
                telemetry=telemetry,
            )
        except (UnexpectedModelBehavior, ModelHTTPError, ValidationError, ValueError):
            return AnalystResult(business_summary="", model_id=self._model_id)
