from __future__ import annotations

import json
import logging
import re
from datetime import UTC, datetime
from typing import Any

from opentelemetry import metrics
from opentelemetry.metrics import Counter, Histogram, Meter, UpDownCounter

from dnoscanner.contracts.context import ContextOptimization, LLMCallTelemetry

SENSITIVE_NAMES = ("authorization", "cookie", "credential", "dsn", "password", "secret", "token")
SENSITIVE_PATTERN = re.compile(r"(?i)\b(authorization|cookie|credential|dsn|password|secret|token)=([^\s,;]+)")
NUMERIC_TELEMETRY_FIELDS = {
    "baseline_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "context_token_savings",
    "context_tokens",
    "input_tokens",
    "optimized_tokens",
    "output_tokens",
    "token_estimate",
    "token_savings",
    "tokens",
}


def redact_text(value: str) -> str:
    return SENSITIVE_PATTERN.sub(lambda match: f"{match.group(1)}=[redacted]", value)


def redact_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: (
                redact_value(item)
                if key in NUMERIC_TELEMETRY_FIELDS and isinstance(item, int | float) and not isinstance(item, bool)
                else "[redacted]"
                if any(name in key.lower() for name in SENSITIVE_NAMES)
                else redact_value(item)
            )
            for key, item in value.items()
        }
    if isinstance(value, list | tuple):
        return [redact_value(item) for item in value]
    if isinstance(value, str):
        return redact_text(value)
    return value


class JsonLogFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "timestamp": datetime.now(UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for name in ("correlation_id", "causation_id", "engagement_id", "action_id"):
            value = getattr(record, name, None)
            if value is not None:
                payload[name] = str(value)
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(redact_value(payload), ensure_ascii=False, separators=(",", ":"), sort_keys=True)


class CoreMetrics:
    def __init__(self, meter: Meter | None = None) -> None:
        meter = meter or metrics.get_meter("dnoscanner.core")
        self._outbox_lag: UpDownCounter = meter.create_up_down_counter(
            "dnoscanner.outbox.lag",
            description="Events claimed or completed in the outbox",
        )
        self._planning_rounds: Counter = meter.create_counter(
            "dnoscanner.planning.rounds",
            description="Completed planning rounds",
        )
        self._accepted_intents: Counter = meter.create_counter(
            "dnoscanner.planning.accepted_intents",
            description="Intents accepted by deterministic planning",
        )
        self._planning_skips: Counter = meter.create_counter(
            "dnoscanner.planning.skipped_llm_calls",
            description="Planning rounds that did not require an LLM call",
        )
        self._context_tokens: Counter = meter.create_counter(
            "dnoscanner.context.estimated_tokens",
            description="Estimated tokens in compiled contexts",
        )
        self._context_slices: Counter = meter.create_counter(
            "dnoscanner.context.artifact_slices",
            description="Bounded artifact slices included in contexts",
        )
        self._context_token_savings: UpDownCounter = meter.create_up_down_counter(
            "dnoscanner.context.token_savings",
            description="Estimated tokens removed by deterministic context compaction",
        )
        self._context_compaction_duration: Histogram = meter.create_histogram(
            "dnoscanner.context.compaction_duration_us",
            description="Deterministic context compaction duration in microseconds",
        )
        self._context_recall: Histogram = meter.create_histogram(
            "dnoscanner.context.compaction_recall",
            description="Reference and artifact-content recall after context compaction",
        )
        self._llm_calls: Counter = meter.create_counter(
            "dnoscanner.llm.calls",
            description="PydanticAI and other agent calls",
        )
        self._llm_tokens: Counter = meter.create_counter(
            "dnoscanner.llm.tokens",
            description="Input and output model tokens",
        )
        self._llm_cost: Counter = meter.create_counter(
            "dnoscanner.llm.cost_minor",
            description="Model cost in minor currency units",
        )
        self._llm_cache_tokens: Counter = meter.create_counter(
            "dnoscanner.llm.cache_tokens",
            description="Provider-reported cache reads and writes",
        )
        self._llm_duration: Histogram = meter.create_histogram(
            "dnoscanner.llm.duration_ms",
            description="Model call duration in milliseconds",
        )

    def outbox_claimed(self, count: int) -> None:
        self._outbox_lag.add(count)

    def outbox_published(self, count: int) -> None:
        self._outbox_lag.add(-count)

    def planning_round(self, accepted_intents: int) -> None:
        self._planning_rounds.add(1)
        self._accepted_intents.add(accepted_intents)

    def planning_skipped(self, reason: str) -> None:
        self._planning_skips.add(1, {"reason": reason})

    def context_compiled(self, token_estimate: int, slices: int) -> None:
        self._context_tokens.add(token_estimate)
        self._context_slices.add(slices)

    def context_optimized(self, result: ContextOptimization) -> None:
        self._context_token_savings.add(result.token_savings)
        self._context_compaction_duration.record(result.duration_us)
        for kind, value in (
            ("observation_reference", result.observation_reference_recall),
            ("evidence_reference", result.evidence_reference_recall),
            ("artifact_content", result.artifact_content_recall),
        ):
            self._context_recall.record(value, {"kind": kind})

    def llm_call(self, telemetry: LLMCallTelemetry) -> None:
        attributes: dict[str, Any] = {"outcome": telemetry.validated_outcome, "shadow": telemetry.shadow}
        self._llm_calls.add(1, attributes)
        self._llm_tokens.add(telemetry.input_tokens, {**attributes, "direction": "input"})
        self._llm_tokens.add(telemetry.output_tokens, {**attributes, "direction": "output"})
        self._llm_cost.add(telemetry.cost_minor, attributes)
        self._llm_cache_tokens.add(telemetry.cache_read_tokens, {**attributes, "direction": "read"})
        self._llm_cache_tokens.add(telemetry.cache_write_tokens, {**attributes, "direction": "write"})
        self._llm_duration.record(telemetry.duration_ms, attributes)
