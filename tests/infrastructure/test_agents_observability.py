from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from openai import APITimeoutError
from pydantic_ai import UnexpectedModelBehavior
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.models.test import TestModel

from dnoscanner.config import ProviderConfig
from dnoscanner.contracts.workflows import IntentWorkflowInput
from dnoscanner.domain.budget import Usage
from dnoscanner.domain.common import Fingerprint
from dnoscanner.domain.execution import Action, ActionSpec
from dnoscanner.domain.ids import BudgetId, new_id
from dnoscanner.infrastructure.agents.analyst import PydanticAIAnalyst
from dnoscanner.infrastructure.agents.pydantic_ai import PydanticAIPlanner
from dnoscanner.infrastructure.temporal.activities import CoreActivities
from dnoscanner.ports.agents import PlannerFailureKind, PlanningContext
from dnoscanner.ports.analyst import AnalystExecutionError
from dnoscanner.ports.execution import ExecutionContext, ExecutorOutcome, ExecutorResult
from dnoscanner.ports.verifiers import Verdict, VerificationContext
from dnoscanner.telemetry import ConsoleLogFormatter, JsonLogFormatter


class _RaisingAgent:
    def __init__(self, exc: Exception) -> None:
        self._exc = exc

    async def run(self, prompt: str) -> Any:
        raise self._exc


class _FixedClock:
    def now(self) -> datetime:
        return datetime(2026, 1, 1, tzinfo=UTC)


def _context() -> PlanningContext:
    return PlanningContext(
        engagement_id=new_id(),
        state_hash=Fingerprint.create("test", "state"),
        goals=(),
        coverage=(),
        hypotheses=(),
        active_intents=(),
        context_hash=Fingerprint.create("test", "context"),
    )


def _analyst() -> PydanticAIAnalyst:
    return PydanticAIAnalyst(ProviderConfig(enabled=True, model="test-analyst", base_url="http://127.0.0.1:9/v1"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc", "kind"),
    [
        (
            ModelHTTPError(
                status_code=401,
                model_name="test-analyst",
                body={"error": {"message": "bad credentials token=sk-live-secret"}},
            ),
            PlannerFailureKind.UNAVAILABLE,
        ),
        (APITimeoutError(request=httpx.Request("POST", "http://127.0.0.1:9/v1/chat")), PlannerFailureKind.TIMEOUT),
        (UnexpectedModelBehavior("invalid JSON output"), PlannerFailureKind.SCHEMA_INVALID),
    ],
)
async def test_analyst_llm_failures_raise_actionable_error_and_log(
    exc: Exception,
    kind: PlannerFailureKind,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    analyst = _analyst()
    monkeypatch.setattr(analyst, "_agent", _RaisingAgent(exc))

    with (
        caplog.at_level(logging.WARNING, logger="dnoscanner.infrastructure.agents.analyst"),
        pytest.raises(AnalystExecutionError) as captured,
    ):
        await analyst.analyze(_context())

    error = captured.value
    assert error.failure_kind == kind.value
    assert error.reason and error.reason in str(error)
    assert "sk-live-secret" not in str(error) and "sk-live-secret" not in error.reason
    if isinstance(exc, ModelHTTPError):
        assert "HTTP 401" in error.reason and "bad credentials" in error.reason
    if isinstance(exc, APITimeoutError):
        assert error.reason
    assert error.telemetry is not None
    assert error.telemetry.validated_outcome == kind.value
    assert error.telemetry.failure_reason == error.reason

    formatted = [JsonLogFormatter().format(record) for record in caplog.records if record.name.endswith("analyst")]
    assert any("analyst LLM call failed" in line for line in formatted)
    assert all("sk-live-secret" not in line for line in formatted)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc", "kind", "fragment"),
    [
        (
            ModelHTTPError(status_code=429, model_name="m", body={"error": {"message": "rate limit"}}),
            PlannerFailureKind.UNAVAILABLE,
            "HTTP 429",
        ),
        (
            APITimeoutError(request=httpx.Request("POST", "http://127.0.0.1:9/v1/chat")),
            PlannerFailureKind.TIMEOUT,
            "timed out",
        ),
    ],
)
async def test_planner_provider_failures_record_reason_and_log(
    exc: Exception,
    kind: PlannerFailureKind,
    fragment: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    planner = PydanticAIPlanner(TestModel(), _FixedClock())
    monkeypatch.setattr(planner, "_agent", _RaisingAgent(exc))

    with caplog.at_level(logging.WARNING, logger="dnoscanner.infrastructure.agents.pydantic_ai"):
        result = await planner.plan(_context())

    assert result.failure == kind
    assert result.telemetry is not None and result.telemetry.failure_reason
    assert fragment in result.telemetry.failure_reason
    assert any(record.getMessage() == "planner LLM call failed" for record in caplog.records)


@pytest.mark.asyncio
async def test_execute_action_activity_logs_lifecycle_and_redacts_reason(
    scope: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    engagement_id = new_id()
    action = Action.create(
        engagement_id,
        new_id(),
        ActionSpec.create("http.request", "https://example.com", {"path": "/a"}),
    )
    input_data = IntentWorkflowInput(
        workspace_id=new_id(),
        engagement_id=engagement_id,
        action=action,
        budget_id=BudgetId(new_id()),
        budget_version=1,
        estimate=Usage(requests=1),
    )

    class _Actions:
        async def execution_context(
            self, workspace_id: Any, engagement_id: Any, *, correlation_id: Any
        ) -> ExecutionContext:
            return ExecutionContext(workspace_id=workspace_id, scope=scope, correlation_id=correlation_id)

    class _Executor:
        async def execute(self, action: Action, attempt: int, context: ExecutionContext | None) -> ExecutorResult:
            return ExecutorResult(outcome=ExecutorOutcome.FAILED, reason="upstream 502 password=topsecret")

    activities = CoreActivities(_Actions(), _Executor(), _FixedClock())  # type: ignore[arg-type]

    with caplog.at_level(logging.INFO, logger="dnoscanner.infrastructure.temporal.activities"):
        result = await activities.execute_action(input_data, 1)

    assert result.outcome == ExecutorOutcome.FAILED
    finished = [record for record in caplog.records if record.getMessage() == "action execution finished"]
    assert len(finished) == 1
    record = finished[0]
    assert getattr(record, "action_kind", None) == "http.request"
    assert getattr(record, "outcome", None) == "failed"
    assert getattr(record, "correlation_id", None)
    assert getattr(record, "engagement_id", None) == str(engagement_id)

    for line in [ConsoleLogFormatter().format(record), JsonLogFormatter().format(record)]:
        assert "topsecret" not in line
        assert "password=[redacted]" in line


@pytest.mark.asyncio
async def test_verifier_provider_failure_keeps_inconclusive_and_logs_reason(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from pydantic_ai import Agent

    from dnoscanner.domain.finding import FindingId
    from dnoscanner.domain.verification import VerificationProfile
    from dnoscanner.infrastructure.agents.verifier import PydanticAIVerifier
    from dnoscanner.infrastructure.artifacts.local import LocalArtifactStore

    async def _raise(self: Any, *args: Any, **kwargs: Any) -> Any:
        raise ModelHTTPError(
            status_code=503, model_name="verifier", body={"error": {"message": "overloaded token=secretval"}}
        )

    monkeypatch.setattr(Agent, "run", _raise)
    verifier = PydanticAIVerifier(ProviderConfig(kind="local", model="verifier-test"), LocalArtifactStore(tmp_path))
    context = VerificationContext(
        finding_id=FindingId(new_id()),
        vulnerability_class="authorization",
        asset_ids=(new_id(),),
        evidence=(),
        profile=VerificationProfile("generic", 1),
    )

    with caplog.at_level(logging.WARNING, logger="dnoscanner.infrastructure.agents.verifier"):
        result = await verifier.verify(context)

    assert result.verdict == Verdict.INCONCLUSIVE
    assert any("HTTP 503" in note for note in result.notes)
    assert all("secretval" not in note for note in result.notes)
    lines = [JsonLogFormatter().format(record) for record in caplog.records if record.name.endswith("verifier")]
    assert any("verifier evaluation failed" in line and "HTTP 503" in line for line in lines)
    assert all("secretval" not in line for line in lines)
