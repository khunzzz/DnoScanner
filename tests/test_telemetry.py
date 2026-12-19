from __future__ import annotations

import json
import logging

import pytest

from dnoscanner.contracts.context import ContextOptimization, LLMCallTelemetry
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
    telemetry = redact_value({"token_savings": 20, "api_token": 20, "input_tokens": 10})
    assert telemetry == {"token_savings": 20, "api_token": "[redacted]", "input_tokens": 10}
    assert redact_text("secret=private") == "secret=[redacted]"


def test_metrics_use_noop_provider_by_default() -> None:
    metrics = CoreMetrics()
    metrics.planning_round(2)
    metrics.planning_skipped("unchanged_state")
    metrics.outbox_claimed(1)
    metrics.outbox_published(1)
    metrics.context_compiled(100, 2)
    metrics.context_optimized(
        ContextOptimization(
            baseline_tokens=120,
            optimized_tokens=100,
            token_savings=20,
            baseline_bytes=480,
            optimized_bytes=400,
            observations_before=3,
            observations_after=2,
            artifact_slices_before=3,
            artifact_slices_after=2,
            observation_reference_recall=1,
            evidence_reference_recall=1,
            artifact_content_recall=1,
            duration_us=10,
        )
    )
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


def test_otlp_metrics_are_opt_in_and_reject_credential_urls() -> None:
    from dnoscanner.infrastructure.telemetry import configure_metrics
    from dnoscanner.settings import TelemetrySettings

    assert configure_metrics(TelemetrySettings()) is None
    with pytest.raises(ValueError, match="without credentials"):
        configure_metrics(TelemetrySettings(metrics_endpoint="http://user:private@localhost:4318"))
