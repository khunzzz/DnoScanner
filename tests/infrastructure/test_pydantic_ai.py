from __future__ import annotations

from datetime import datetime
from uuid import uuid4

import pytest
from pydantic_ai.models.test import TestModel

from dnoscanner.contracts.context import AssetReference, ContextSection, EvidenceReference
from dnoscanner.domain.common import Fingerprint
from dnoscanner.domain.engagement import Goal
from dnoscanner.domain.evidence import EvidenceRole
from dnoscanner.domain.ids import ArtifactId, AssetId, EngagementId, EvidenceId
from dnoscanner.infrastructure.agents.pydantic_ai import (
    ModelFinding,
    ModelFindingEvidence,
    ModelHypothesis,
    ModelIntent,
    ModelProposal,
    PydanticAIPlanner,
)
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
async def test_planner_converts_findings_only_with_known_references(now: datetime) -> None:
    asset_id = AssetId(uuid4())
    evidence_id = EvidenceId(uuid4())
    goal = Goal.create("Access control", "Confirmed proof")
    candidate = ModelFinding(
        asset_ids=(asset_id,),
        goal_ids=(goal.id,),
        root_cause="Missing object ownership check",
        vulnerability_class="authorization",
        affected_component="orders API",
        title="Cross-role object read",
        summary="Another role received a private object",
        remediation="Enforce ownership",
        demonstrated_impact="Private fields were returned",
        evidence=(ModelFindingEvidence(evidence_id=evidence_id, role=EvidenceRole.PROOF),),
    )
    planner = PydanticAIPlanner(
        TestModel(custom_output_args=ModelProposal(findings=(candidate,)).model_dump(mode="python")),
        FixedClock(now),
    )
    context = PlanningContext(
        engagement_id=EngagementId(uuid4()),
        state_hash=Fingerprint.create("test", "state"),
        goals=(goal,),
        coverage=(),
        hypotheses=(),
        active_intents=(),
        assets=(AssetReference(id=str(asset_id), origin="https://example.com:443"),),
        evidence=(
            EvidenceReference(
                id=evidence_id,
                artifact_id=ArtifactId(uuid4()),
                role=EvidenceRole.PROOF,
                source="http.replay",
                sha256=Fingerprint.for_bytes(b"proof"),
                size=5,
                captured_at=now,
                target_build="build-1",
                session_version="session-1",
            ),
        ),
        context_hash=Fingerprint.create("test", "context"),
    )

    result = await planner.plan(context)

    assert len(result.findings) == 1
    assert result.findings[0].finding.goal_ids == (goal.id,)
    assert result.findings[0].evidence[0].evidence_id == evidence_id

    unknown = candidate.model_copy(
        update={"evidence": (ModelFindingEvidence(evidence_id=uuid4(), role=EvidenceRole.PROOF),)}
    )
    invalid_planner = PydanticAIPlanner(
        TestModel(custom_output_args=ModelProposal(findings=(unknown,)).model_dump(mode="python")),
        FixedClock(now),
    )
    rejected = await invalid_planner.plan(context)
    assert not rejected.findings
    assert rejected.telemetry is not None and rejected.telemetry.validated_outcome == "schema_invalid"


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
