from __future__ import annotations

import json
import logging

from dnoscanner.contracts.context import LLMCallTelemetry
from dnoscanner.domain.common import Fingerprint
from dnoscanner.telemetry import CoreMetrics, JsonLogFormatter, redact_text, redact_value


def test_sensitive_values_are_redacted_from_logs() -> None:
    record = logging.LogRecord("core", logging.INFO, __file__, 1, "token=private", (), None)
    record.correlation_id = "correlation-1"

    payload = json.loads(JsonLogFormatter().format(record))

    assert "private" not in payload["message"]
    assert payload["message"] == "token=[redacted]"
    assert payload["correlation_id"] == "correlation-1"


def test_nested_sensitive_fields_are_redacted() -> None:
    value = redact_value({"password": "private", "nested": {"cookie": "private", "safe": "value"}})

    assert value == {"password": "[redacted]", "nested": {"cookie": "[redacted]", "safe": "value"}}
    assert redact_text("secret=private") == "secret=[redacted]"


def test_metrics_use_noop_provider_by_default() -> None:
    metrics = CoreMetrics()
    metrics.planning_round(2)
    metrics.outbox_claimed(1)
    metrics.outbox_published(1)
    metrics.context_compiled(100, 2)
    metrics.llm_call(
        LLMCallTelemetry(
            model_id="test",
            state_hash=Fingerprint.create("test", "state"),
            context_hash=Fingerprint.create("test", "context"),
            compiler_version="context-v1",
            prompt_version="planner-v1",
            input_tokens=10,
            output_tokens=5,
            validated_outcome="schema_validated",
            shadow=True,
        )
    )
