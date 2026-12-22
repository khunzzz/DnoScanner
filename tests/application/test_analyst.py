from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from click.testing import CliRunner

from dnoscanner.application.analyst import EngagementAnalystService
from dnoscanner.application.context import ContextCompiler
from dnoscanner.cli import cli
from dnoscanner.domain.brief import ResearchTask
from dnoscanner.domain.engagement import Engagement, Goal, Scope
from dnoscanner.domain.graphs import DomainGraph, GraphKind, GraphNode, Provenance, ProvenanceStatus
from dnoscanner.domain.ids import AssetId, EvidenceId, new_id
from dnoscanner.domain.planning import PlanningState
from dnoscanner.infrastructure.persistence.memory import InMemoryState, InMemoryUnitOfWork
from dnoscanner.ports.agents import PlanningContext
from dnoscanner.ports.analyst import AnalystResult


class FixedClock:
    def __init__(self, now: datetime) -> None:
        self.value = now

    def now(self) -> datetime:
        return self.value


class FakeAnalyst:
    def __init__(self, asset_id: AssetId) -> None:
        self.asset_id = asset_id
        self.calls = 0

    async def analyze(self, context: PlanningContext) -> AnalystResult:
        self.calls += 1
        return AnalystResult(
            business_summary="Shop with coupon payments",
            critical_operations=("coupon redemption",),
            roles=("user_a",),
            high_value_assets=(self.asset_id,),
            research_queue=(
                ResearchTask.create(
                    "Check coupon reuse after refund",
                    90,
                    (self.asset_id,),
                    "Critical value flow",
                ),
            ),
            model_id="fake-analyst",
        )


@pytest.mark.asyncio
async def test_analyst_brief_is_idempotent_and_feeds_planner(
    scope: Scope,
    now: datetime,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = InMemoryState()
    workspace_id = new_id()
    engagement = Engagement.create(workspace_id, "shop", scope, created_at=now).with_goals(
        (Goal.create("Business logic", "Prove coupon invariant"),), now
    )
    asset_id = AssetId(new_id())
    evidence_id = EvidenceId(new_id())
    node = GraphNode.create(
        engagement.id,
        "asset",
        "origin:https://example.com:443",
        {"origin": "https://example.com:443"},
        Provenance("test", ProvenanceStatus.OBSERVED, now, (evidence_id,)),
    )
    node = GraphNode(asset_id, node.engagement_id, node.kind, node.natural_key, node.attributes, node.provenance)
    graph = DomainGraph(engagement.id, GraphKind.ASSET).put_node(node)
    async with InMemoryUnitOfWork(state) as uow:
        await uow.engagements.add(workspace_id, engagement)
        await uow.graphs.add(workspace_id, graph)
        await uow.commit()
    runtime = FakeAnalyst(asset_id)
    service = EngagementAnalystService(
        lambda: InMemoryUnitOfWork(state),
        runtime,
        ContextCompiler(None),
        FixedClock(now),
    )

    first = await service.run(workspace_id, engagement.id, actor="operator", correlation_id=uuid4())
    second = await service.run(workspace_id, engagement.id, actor="operator", correlation_id=uuid4())
    annotated = await service.annotate(
        workspace_id, engagement.id, "Refund timing is important", actor="operator", correlation_id=uuid4()
    )

    assert not first.duplicate and second.duplicate
    assert runtime.calls == 1
    assert annotated.annotations[-1].text == "Refund timing is important"
    async with InMemoryUnitOfWork(state) as uow:
        compiled = await ContextCompiler(None).compile(
            uow,
            engagement,
            PlanningState.create(engagement.id, created_at=now),
            coverage=(),
            hypotheses=(),
            intents=(),
            graphs=(graph,),
            budget=None,
            negative_history=(),
            pivot_reasons=(),
        )
        await uow.commit()
    assert compiled.context.research_queue == first.brief.research_queue
    assert "coupon reuse after refund" in compiled.context.render_prompt()

    monkeypatch.setattr("dnoscanner.cli_commands.analyst._container", lambda state: SimpleNamespace(analyst=service))
    plain = await asyncio.to_thread(
        lambda: CliRunner().invoke(
            cli,
            [
                "--workspace",
                str(workspace_id),
                "--engagement",
                str(engagement.id),
                "brief",
                "show",
                "--plain",
            ],
        )
    )
    assert plain.exit_code == 0, plain.output
    assert "Shop with coupon payments" in plain.output
    assert "Check coupon reuse after refund" in plain.output
    assert "Critical value flow" in plain.output


@pytest.mark.asyncio
async def test_analyst_failure_emits_brief_failed_event_and_reraises(now: datetime, scope: Scope) -> None:
    from dnoscanner.ports.analyst import AnalystExecutionError

    state = InMemoryState()
    workspace_id = new_id()
    engagement = Engagement.create(workspace_id, "shop", scope, created_at=now)
    async with InMemoryUnitOfWork(state) as uow:
        await uow.engagements.add(workspace_id, engagement)
        await uow.commit()

    class FailingAnalyst:
        async def analyze(self, context: PlanningContext) -> AnalystResult:
            raise AnalystExecutionError("unavailable", "HTTP 401: invalid credentials")

    service = EngagementAnalystService(
        lambda: InMemoryUnitOfWork(state),
        FailingAnalyst(),
        ContextCompiler(None),
        FixedClock(now),
    )

    with pytest.raises(AnalystExecutionError, match="HTTP 401"):
        await service.run(workspace_id, engagement.id, actor="operator", correlation_id=uuid4())

    event_types = [event.event_type for event in state.events]
    assert "brief.started" in event_types
    assert "brief.failed" in event_types
    assert "brief.updated" not in event_types
    failed = next(event for event in state.events if event.event_type == "brief.failed")
    assert failed.payload["failure_kind"] == "unavailable"
    assert failed.payload["reason"] == "HTTP 401: invalid credentials"
