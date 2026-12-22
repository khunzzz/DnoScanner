from __future__ import annotations

import json
import logging
import time

from openai import APIError, APITimeoutError
from pydantic import ValidationError
from pydantic_ai import Agent, UnexpectedModelBehavior
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.providers.openai import OpenAIProvider

from dnoscanner.config import ProviderConfig
from dnoscanner.contracts.context import LLMCallTelemetry
from dnoscanner.domain.brief import ResearchTask
from dnoscanner.domain.errors import InvariantViolation
from dnoscanner.domain.ids import AssetId
from dnoscanner.ports.agents import PlannerFailureKind, PlanningContext
from dnoscanner.ports.analyst import AnalystExecutionError, AnalystProposal, AnalystResult
from dnoscanner.telemetry import redact_text, redact_value

logger = logging.getLogger(__name__)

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
        logger.debug("analyst LLM call started", extra={"model_id": self._model_id})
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
            telemetry = self._telemetry(
                context,
                "schema_validated",
                started,
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                cache_read_tokens=usage.cache_read_tokens,
                cache_write_tokens=usage.cache_write_tokens,
            )
            logger.info(
                "analyst LLM call succeeded",
                extra={
                    "model_id": self._model_id,
                    "input_tokens": usage.input_tokens,
                    "output_tokens": usage.output_tokens,
                    "duration_ms": telemetry.duration_ms if telemetry else 0,
                    "abuse_cases": len(proposal.abuse_cases),
                    "research_tasks": len(tasks),
                },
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
        except (APITimeoutError, TimeoutError) as exc:
            kind = PlannerFailureKind.TIMEOUT
            reason = redact_text(str(exc) or "request timed out")[:300]
            cause: Exception = exc
        except ModelHTTPError as exc:
            kind = PlannerFailureKind.UNAVAILABLE
            reason = f"HTTP {exc.status_code}: {redact_text(_body_message(exc.body))}"[:300]
            cause = exc
        except APIError as exc:
            kind = PlannerFailureKind.UNAVAILABLE
            reason = redact_text(str(exc) or type(exc).__name__)[:300]
            cause = exc
        except (UnexpectedModelBehavior, ValidationError) as exc:
            kind = PlannerFailureKind.SCHEMA_INVALID
            reason = redact_text(_validation_reason(exc))[:300]
            cause = exc
        except (InvariantViolation, ValueError) as exc:
            kind = PlannerFailureKind.POLICY_REJECTED
            reason = redact_text(str(exc))[:300]
            cause = exc
        except Exception as exc:
            logger.error(
                "analyst LLM call failed with unexpected error",
                extra={"model_id": self._model_id, "error_type": type(exc).__name__},
            )
            raise

        telemetry = self._telemetry(context, kind.value, started, failure_reason=reason)
        logger.warning(
            "analyst LLM call failed",
            extra={"model_id": self._model_id, "failure": kind.value, "failure_reason": reason},
        )
        raise AnalystExecutionError(kind.value, reason, telemetry) from cause

    def _telemetry(
        self,
        context: PlanningContext,
        outcome: str,
        started: float,
        *,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cache_read_tokens: int = 0,
        cache_write_tokens: int = 0,
        failure_reason: str | None = None,
    ) -> LLMCallTelemetry | None:
        if context.context_hash is None:
            return None
        return LLMCallTelemetry(
            model_id=self._model_id,
            state_hash=context.state_hash,
            context_hash=context.context_hash,
            compiler_version=context.compiler_version,
            prompt_version=context.prompt_version,
            section_bytes=tuple((item.name, len(item.content_json.encode("utf-8"))) for item in context.sections),
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_tokens=cache_read_tokens,
            cache_write_tokens=cache_write_tokens,
            duration_ms=int((time.monotonic() - started) * 1000),
            validated_outcome=outcome,
            failure_reason=failure_reason,
            shadow=True,
        )


def _body_message(body: object) -> str:
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict):
            message = error.get("message")
            if isinstance(message, str):
                return message
        top_message = body.get("message")
        if isinstance(top_message, str):
            return top_message
        return json.dumps(redact_value(body), ensure_ascii=False)[:240]
    if body is None:
        return "no response body"
    return str(body)[:240]


def _validation_reason(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        fields = [
            f"{'.'.join(str(part) for part in error['loc'])}:{error['type']}:{error['msg']}" for error in exc.errors()
        ]
        return "; ".join(fields)[:280] or str(exc)
    return str(exc) or type(exc).__name__
