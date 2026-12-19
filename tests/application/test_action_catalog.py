from __future__ import annotations

from datetime import datetime
from uuid import uuid4

import pytest
from pydantic_ai.models.test import TestModel

from dnoscanner.application.action_catalog import ActionCatalog
from dnoscanner.application.context import ContextCompiler
from dnoscanner.contracts.context import AssetReference, ContextSection
from dnoscanner.contracts.extensions import ExtensionManifest, ToolExecution
from dnoscanner.contracts.traffic import ReplayMode, RequestTemplate
from dnoscanner.domain.common import Fingerprint, canonical_json
from dnoscanner.domain.engagement import Engagement, Goal, Scope
from dnoscanner.domain.ids import AssetId, EvidenceId, RequestTemplateId
from dnoscanner.domain.planning import PlanningState
from dnoscanner.domain.tools import LockedTool, ToolLock
from dnoscanner.infrastructure.agents.pydantic_ai import ModelIntent, ModelProposal, PydanticAIPlanner
from dnoscanner.infrastructure.persistence.memory import InMemoryState, InMemoryUnitOfWork
from dnoscanner.ports.agents import PlanningContext


class FixedClock:
    def __init__(self, now: datetime) -> None:
        self.now_value = now

    def now(self) -> datetime:
        return self.now_value


def make_template(scope: Scope, engagement_id, now: datetime) -> RequestTemplate:
    return RequestTemplate(
        id=RequestTemplateId(uuid4()),
        engagement_id=engagement_id,
        origin=scope.origins[0],
        method="GET",
        path="/orders/1",
        source_evidence_id=EvidenceId(uuid4()),
        source_role="user_a",
        created_at=now,
    )


@pytest.mark.asyncio
async def test_context_contains_actions_and_real_template_references(scope: Scope, now: datetime) -> None:
    state = InMemoryState()
    workspace_id = uuid4()
    engagement = (
        Engagement.create(workspace_id, "shop", scope, created_at=now)
        .with_goals((Goal.create("Access control", "Fresh proof"),), now)
        .mark_ready(now)
        .start(now)
    )
    template = make_template(scope, engagement.id, now)
    async with InMemoryUnitOfWork(state) as uow:
        await uow.request_templates.add(engagement.workspace_id, template)
        await uow.commit()

    async with InMemoryUnitOfWork(state) as uow:
        compiled = await ContextCompiler(None).compile(
            uow,
            engagement,
            PlanningState.create(engagement.id, created_at=now),
            coverage=(),
            hypotheses=(),
            intents=(),
            graphs=(),
            budget=None,
            negative_history=(),
            pivot_reasons=(),
        )
        await uow.commit()

    assert {item.kind for item in compiled.context.actions} >= {"http.request", "protocol.http2"}
    assert [item.id for item in compiled.context.request_templates] == [str(template.id)]
    assert template.side_effecting is False
    assert [item.origin for item in compiled.context.assets] == [scope.origins[0].key]
    assert str(template.id) in compiled.context.render_prompt()


@pytest.mark.asyncio
async def test_planner_accepts_only_catalog_action_with_known_template(scope: Scope, now: datetime) -> None:
    engagement_id = uuid4()
    template = make_template(scope, engagement_id, now)
    asset_id = AssetId(uuid4())
    actions = ActionCatalog().describe((template,))
    templates = ActionCatalog.templates((template,))
    intent = ModelIntent(
        action_kind="http.request",
        target=template.origin.key,
        parameters={
            "template_id": str(template.id),
            "role": "user_b",
            "replay_mode": ReplayMode.PROOF.value,
            "noise_profile": "low",
        },
        asset_ids=(asset_id,),
    )
    planner = PydanticAIPlanner(
        TestModel(custom_output_args=ModelProposal(intents=(intent,)).model_dump(mode="python")),
        FixedClock(now),
    )
    context = PlanningContext(
        engagement_id=engagement_id,
        state_hash=Fingerprint.create("test", "state"),
        goals=(),
        coverage=(),
        hypotheses=(),
        active_intents=(),
        assets=(AssetReference(id=str(asset_id), origin=template.origin.key),),
        actions=actions,
        request_templates=templates,
        sections=(ContextSection(name="actions", content_json="[]"),),
        context_hash=Fingerprint.create("test", "context"),
    )

    result = await planner.plan(context)

    assert len(result.intents) == 1
    assert result.intents[0].action.parameters["template_id"] == str(template.id)

    post_template = template.model_copy(update={"method": "POST"})
    post_intent = intent.model_copy(update={"parameters": {**intent.parameters, "template_id": str(post_template.id)}})
    post_planner = PydanticAIPlanner(
        TestModel(custom_output_args=ModelProposal(intents=(post_intent,)).model_dump(mode="python")),
        FixedClock(now),
    )
    post_context = context.model_copy(update={"request_templates": ActionCatalog.templates((post_template,))})
    post_result = await post_planner.plan(post_context)
    assert post_result.intents[0].action.side_effecting is True

    unknown = intent.model_copy(update={"parameters": {**intent.parameters, "template_id": str(uuid4())}})
    invalid_planner = PydanticAIPlanner(
        TestModel(custom_output_args=ModelProposal(intents=(unknown,)).model_dump(mode="python")),
        FixedClock(now),
    )
    rejected = await invalid_planner.plan(context)

    assert not rejected.intents
    assert rejected.telemetry is not None and rejected.telemetry.validated_outcome == "schema_invalid"


@pytest.mark.asyncio
async def test_locked_tool_action_is_bound_by_code(scope: Scope, now: datetime) -> None:
    manifest = ExtensionManifest(
        api_version=1,
        name="scanner",
        version="1.0.0",
        capabilities=("http.scan",),
        input_schema_json='{"type":"object"}',
        output_schema_json='{"type":"object"}',
        platforms=("linux",),
        image_digest="sha256:" + "a" * 64,
        execution=ToolExecution(command=("scanner", "{target}"), side_effecting=True),
    )
    manifest_json = canonical_json(manifest.model_dump(mode="json"))
    locked = LockedTool("scanner", "1.0.0", manifest_json, Fingerprint.for_bytes(manifest_json.encode()))
    lock = ToolLock.create(uuid4(), (locked,), 1, created_at=now)
    actions = ActionCatalog().describe((), lock)
    asset_id = AssetId(uuid4())
    model_intent = ModelIntent(
        action_kind="tool.scanner",
        target=scope.origins[0].key,
        parameters={"input": {}},
        asset_ids=(asset_id,),
    )
    planner = PydanticAIPlanner(
        TestModel(custom_output_args=ModelProposal(intents=(model_intent,)).model_dump(mode="python")),
        FixedClock(now),
    )
    context = PlanningContext(
        engagement_id=uuid4(),
        state_hash=Fingerprint.create("test", "state"),
        goals=(),
        coverage=(),
        hypotheses=(),
        active_intents=(),
        assets=(AssetReference(id=str(asset_id), origin=scope.origins[0].key),),
        actions=actions,
        context_hash=Fingerprint.create("test", "context"),
    )

    result = await planner.plan(context)

    assert len(result.intents) == 1
    action = result.intents[0].action
    assert action.parameters["lock_id"] == str(lock.id)
    assert action.parameters["tool_name"] == "scanner"
    assert action.parameters["tool_version"] == "1.0.0"
    assert action.side_effecting is True
