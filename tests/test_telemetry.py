from __future__ import annotations

import json
import logging
from collections.abc import Iterator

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


@pytest.fixture(autouse=True)
def _restore_root_logging() -> Iterator[None]:
    root = logging.getLogger()
    original_level = root.level
    yield
    for handler in [h for h in root.handlers if getattr(h, "_dnoscanner_handler", False)]:
        root.removeHandler(handler)
        handler.close()
    root.setLevel(original_level)


def test_configure_logging_json_emits_context_and_redacts_secrets(capsys: pytest.CaptureFixture[str]) -> None:
    from dnoscanner.settings import TelemetrySettings
    from dnoscanner.telemetry import bind_log_context, configure_logging

    settings = TelemetrySettings(log_level="debug", log_format="json")
    assert settings.log_level == "DEBUG"
    configure_logging(settings, force=True)
    configure_logging(settings)
    marked = [h for h in logging.getLogger().handlers if getattr(h, "_dnoscanner_handler", False)]
    assert len(marked) == 1

    log = logging.getLogger("dnoscanner.test.json")
    with bind_log_context(engagement_id="eng-1", correlation_id="corr-1", action_id="act-1"):
        log.info(
            "token=supersecret call started",
            extra={"action_kind": "http.request", "api_key": "raw-key", "input_tokens": 12},
        )
    log.info("outside context")

    err = capsys.readouterr().err
    assert "supersecret" not in err and "raw-key" not in err
    payloads = [json.loads(line) for line in err.strip().splitlines() if line.strip()]
    inside = next(item for item in payloads if item["logger"] == "dnoscanner.test.json" and "engagement_id" in item)
    assert inside["correlation_id"] == "corr-1"
    assert inside["action_id"] == "act-1"
    assert inside["action_kind"] == "http.request"
    assert inside["api_key"] == "[redacted]"
    assert inside["input_tokens"] == 12
    assert inside["message"] == "token=[redacted] call started"
    outside = next(item for item in payloads if item.get("message") == "outside context")
    assert "engagement_id" not in outside


def test_configure_logging_console_format_and_settings_validation(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from pydantic import ValidationError

    from dnoscanner.settings import TelemetrySettings
    from dnoscanner.telemetry import configure_logging

    configure_logging(TelemetrySettings(log_level="INFO", log_format="console"), force=True)
    logging.getLogger("dnoscanner.test.console").warning(
        "request failed password=abc", extra={"outcome": "failed", "authorization": "Bearer rawtoken123"}
    )
    err = capsys.readouterr().err
    assert "request failed password=[redacted]" in err
    assert "outcome=failed" in err
    assert "abc" not in err and "rawtoken123" not in err and "Bearer rawtoken123" not in err

    with pytest.raises(ValidationError):
        TelemetrySettings(log_level="TRACEY")
    with pytest.raises(ValidationError):
        TelemetrySettings(log_format="xml")
