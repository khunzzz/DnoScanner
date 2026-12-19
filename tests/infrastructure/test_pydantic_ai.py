from __future__ import annotations

from datetime import datetime
from uuid import uuid4

import pytest
from pydantic_ai.models.test import TestModel

from dnoscanner.contracts.context import AssetReference, ContextSection
from dnoscanner.domain.common import Fingerprint
from dnoscanner.domain.ids import AssetId, EngagementId
from dnoscanner.infrastructure.agents.pydantic_ai import ModelHypothesis, ModelIntent, ModelProposal, PydanticAIPlanner
from dnoscanner.ports.agents import PlanningContext


class FixedClock:
    def __init__(self, now: datetime) -> None:
        self.value = now

    def now(self) -> datetime:
        return self.value


@pytest.mark.asyncio
async def test_pydantic_ai_structured_output_is_converted_to_proposals(now: datetime) -> None:
    asset_id = AssetId(uuid4())
    engagement_id = EngagementId(uuid4())
    value = ModelProposal(
        hypotheses=(
            ModelHypothesis(
                statement="Cross-role access may be possible",
                asset_ids=(asset_id,),
                role="user_b",
                risk_area="authorization",
                action_class="replay",
                minimal_experiment="Replay another role request",
                success_criteria="Private object returned",
                falsification_criteria="Access denied",
            ),
        ),
        intents=(
            ModelIntent(
                action_kind="http.request",
                target="https://example.com",
                parameters={"method": "GET"},
                asset_ids=(asset_id,),
                hypothesis_index=0,
            ),
        ),
    )
    model = TestModel(custom_output_args=value.model_dump(mode="python"), model_name="test-planner")
    planner = PydanticAIPlanner(model, FixedClock(now), shadow=True)
    state_hash = Fingerprint.create("test", "state")
    context = PlanningContext(
        engagement_id=engagement_id,
        state_hash=state_hash,
        goals=(),
        coverage=(),
        hypotheses=(),
        active_intents=(),
        assets=(AssetReference(id=str(asset_id), origin="https://example.com:443"),),
        sections=(ContextSection(name="assets", content_json="[]"),),
        context_hash=Fingerprint.create("test", "context"),
    )

    result = await planner.plan(context)

    assert result.model_id == "test-planner"
    assert len(result.hypotheses) == 1 and len(result.intents) == 1
    assert result.intents[0].hypothesis_id == result.hypotheses[0].id
    assert result.telemetry is not None
    assert result.telemetry.validated_outcome == "schema_validated"
    assert result.telemetry.shadow
    assert result.telemetry.input_tokens > 0


@pytest.mark.asyncio
async def test_pydantic_ai_rejects_unknown_assets(now: datetime) -> None:
    value = ModelProposal(
        hypotheses=(
            ModelHypothesis(
                statement="Unknown asset",
                asset_ids=(uuid4(),),
                role="user_b",
                risk_area="authorization",
                action_class="replay",
                minimal_experiment="Replay",
                success_criteria="Success",
                falsification_criteria="Failure",
            ),
        )
    )
    planner = PydanticAIPlanner(TestModel(custom_output_args=value.model_dump(mode="python")), FixedClock(now))
    context = PlanningContext(
        engagement_id=EngagementId(uuid4()),
        state_hash=Fingerprint.create("test", "state"),
        goals=(),
        coverage=(),
        hypotheses=(),
        active_intents=(),
        context_hash=Fingerprint.create("test", "context"),
    )

    result = await planner.plan(context)

    assert not result.hypotheses and not result.intents
    assert result.telemetry is not None and result.telemetry.validated_outcome == "schema_invalid"


@pytest.mark.asyncio
async def test_freehand_pydantic_ai_exposes_shell_tool() -> None:
    from dnoscanner.config import ProviderConfig
    from dnoscanner.infrastructure.agents.freehand import PydanticAIFreehand
    from dnoscanner.ports.freehand import ShellResult

    calls = 0

    async def shell(command: tuple[str, ...], timeout_seconds: float) -> ShellResult:
        nonlocal calls
        calls += 1
        return ShellResult(exit_code=0, stdout="ok", stderr="", status="succeeded")

    model = TestModel(
        call_tools=["shell_tool"],
        custom_output_args={"summary": "done", "completion_requested": True},
    )
    result = await PydanticAIFreehand(ProviderConfig(kind="local", model="test"), model=model).run("goal", shell)

    assert result.response.summary == "done"
    assert calls == 1
