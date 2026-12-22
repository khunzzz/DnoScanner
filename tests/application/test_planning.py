from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from uuid import uuid4

import pytest

from dnoscanner.application.errors import OptimisticConcurrencyError
from dnoscanner.application.planning import PlanningService, PlanningSignals
from dnoscanner.contracts.traffic import BodySpec, RequestTemplate
from dnoscanner.domain.budget import BudgetAccount, Usage
from dnoscanner.domain.common import deterministic_id
from dnoscanner.domain.coverage import CoverageRecord, ObservationBounds, WebCoverageCell
from dnoscanner.domain.engagement import Engagement, Goal, Scope, Workspace
from dnoscanner.domain.errors import InvariantViolation
from dnoscanner.domain.evidence import ArtifactRef
from dnoscanner.domain.execution import ActionSpec, Intent, IntentState
from dnoscanner.domain.hypothesis import Hypothesis, NegativeResult
from dnoscanner.domain.ids import AssetId, EngagementId, EvidenceId, RequestTemplateId, WorkspaceId, new_id
from dnoscanner.domain.planning import CompletionStatus, PlanningState, RecoveryAction
from dnoscanner.infrastructure.persistence.memory import InMemoryState, InMemoryUnitOfWork
from dnoscanner.ports.agents import PlannerFailureKind, PlannerProposal, PlanningContext


class FixedClock:
    def __init__(self, value: datetime) -> None:
        self._value = value

    def now(self) -> datetime:
        return self._value


class FakeAgent:
    def __init__(self, proposals: list[PlannerProposal]) -> None:
        self._proposals = proposals
        self.contexts: list[PlanningContext] = []

    async def plan(self, context: PlanningContext) -> PlannerProposal:
        self.contexts.append(context)
        return self._proposals.pop(0) if self._proposals else PlannerProposal()


async def setup(
    scope: Scope,
    now: datetime,
    agent: FakeAgent,
    engagement_id: EngagementId | None = None,
):
    state = InMemoryState()
    workspace = Workspace.create("client")
    engagement = Engagement.create(workspace.id, "shop", scope, created_at=now)
    engagement = engagement.with_goals((Goal.create("Goal", "Proof"),), now).mark_ready(now).start(now)
    if engagement_id is not None:
        engagement = replace(engagement, id=engagement_id)
    budget = BudgetAccount.create(engagement.id, Usage(actions=20), created_at=now)
    async with InMemoryUnitOfWork(state) as uow:
        await uow.workspaces.add(workspace.id, workspace)
        await uow.engagements.add(workspace.id, engagement)
        await uow.budgets.add(workspace.id, budget)
        await uow.commit()
    service = PlanningService(lambda: InMemoryUnitOfWork(state), FixedClock(now), agent)
    return state, service, workspace, engagement, budget


def make_intent(engagement_id: EngagementId, asset_id: AssetId, now: datetime, number: int = 1) -> Intent:
    return Intent.propose(
        engagement_id,
        ActionSpec.create("probe", "local", {"number": number}),
        (asset_id,),
        created_at=now,
    )


def make_template(
    engagement_id: EngagementId,
    scope: Scope,
    now: datetime,
    *,
    method: str = "GET",
    path: str = "/account",
    body_role: str | None = None,
) -> RequestTemplate:
    body = None
    if body_role is not None:
        artifact = ArtifactRef.create(
            engagement_id,
            b"email=&password=",
            "application/x-www-form-urlencoded",
            body_role,
            created_at=now,
        )
        body = BodySpec(artifact=artifact, media_type="application/x-www-form-urlencoded")
    return RequestTemplate(
        id=RequestTemplateId(new_id()),
        engagement_id=engagement_id,
        origin=scope.origins[0],
        method=method,
        path=path,
        body=body,
        source_evidence_id=EvidenceId(new_id()),
        source_role="anonymous",
        created_at=now,
    )


def make_hypothesis(engagement_id: EngagementId, asset_id: AssetId, now: datetime) -> Hypothesis:
    return Hypothesis.create(
        engagement_id,
        "Role bypass",
        (asset_id,),
        "user_a",
        "authorization",
        "cross_role",
        (),
        "Replay",
        "Object returned",
        "Access denied",
        created_at=now,
    )


@pytest.mark.asyncio
async def test_coverage_first_starts_browser_without_llm(scope: Scope, now: datetime) -> None:
    agent = FakeAgent([])
    state, _, workspace, engagement, _ = await setup(scope, now, agent)
    service = PlanningService(
        lambda: InMemoryUnitOfWork(state),
        FixedClock(now),
        agent,
        action_kinds=("browser.capture",),
    )

    result = await service.run_round(workspace.id, engagement.id, actor="planner", correlation_id=uuid4())

    assert not result.planner_called
    assert not agent.contexts
    assert len(result.accepted_intent_ids) == 1
    async with InMemoryUnitOfWork(state) as uow:
        intent = await uow.intents.get(workspace.id, result.accepted_intent_ids[0])
        planning = await uow.planning.list(workspace.id, engagement.id)
        await uow.commit()
    assert intent is not None
    assert intent.action.kind == "browser.capture"
    assert intent.action.parameters["path"] == "/"
    assert intent.action.parameters["max_requests"] == 20
    assert planning[0].rounds[-1].planner_called is False


@pytest.mark.asyncio
async def test_coverage_first_replays_safe_and_browser_form_templates_without_llm(
    scope: Scope,
    now: datetime,
) -> None:
    engagement_id = EngagementId(new_id())
    asset_id = AssetId(deterministic_id("dnoscanner.asset.v1", (str(engagement_id), scope.origins[0].key)))
    templates = (
        make_template(engagement_id, scope, now),
        make_template(engagement_id, scope, now, method="POST", path="/login", body_role="browser.form"),
        make_template(engagement_id, scope, now, method="POST", path="/imported", body_role="anonymous"),
    )
    agent = FakeAgent([])
    state, service, workspace, engagement, _ = await setup(scope, now, agent, engagement_id)
    async with InMemoryUnitOfWork(state) as uow:
        for template in templates:
            await uow.request_templates.add(workspace.id, template)
            cell = WebCoverageCell(asset_id, template.path, template.method, template.source_role, "unassessed")
            await uow.coverage.add(workspace.id, CoverageRecord.unexplored(engagement.id, cell))
        await uow.commit()

    result = await service.run_round(workspace.id, engagement.id, actor="planner", correlation_id=uuid4())

    assert not result.planner_called
    assert not agent.contexts
    assert len(result.accepted_intent_ids) == 2
    async with InMemoryUnitOfWork(state) as uow:
        intents = await uow.intents.list(workspace.id, engagement.id)
        await uow.commit()
    assert {intent.action.parameters["template_id"] for intent in intents} == {
        str(templates[0].id),
        str(templates[1].id),
    }
    login = next(intent for intent in intents if intent.action.parameters["template_id"] == str(templates[1].id))
    assert login.action.side_effecting


@pytest.mark.asyncio
async def test_empty_planner_is_blocker_not_success(scope: Scope, now: datetime) -> None:
    agent = FakeAgent([])
    _, service, workspace, engagement, _ = await setup(scope, now, agent)

    result = await service.run_round(
        workspace.id,
        engagement.id,
        actor="planner",
        correlation_id=uuid4(),
    )

    assert result.decision.status == CompletionStatus.BLOCKED
    assert result.recovery is not None and result.recovery.action == RecoveryAction.ASK_OPERATOR
    assert result.planner_called
    assert not result.accepted_intent_ids


@pytest.mark.asyncio
async def test_planning_dedups_and_skips_unchanged_state(scope: Scope, now: datetime, asset_id: AssetId) -> None:
    hypothesis = make_hypothesis(engagement_id := EngagementId(new_id()), asset_id, now)
    intent = make_intent(engagement_id, asset_id, now)
    agent = FakeAgent([PlannerProposal(hypotheses=(hypothesis, hypothesis), intents=(intent, intent))])
    _, service, workspace, engagement, _ = await setup(scope, now, agent, engagement_id)

    result = await service.run_round(workspace.id, engagement.id, actor="planner", correlation_id=uuid4())
    assert len(result.accepted_intent_ids) == 1
    assert result.duplicate_count == 2
    assert len(agent.contexts) == 1

    unchanged = await service.run_round(workspace.id, engagement.id, actor="planner", correlation_id=uuid4())
    assert not unchanged.planner_called
    assert len(agent.contexts) == 1


@pytest.mark.asyncio
async def test_duplicate_hypothesis_intent_uses_canonical_id(
    scope: Scope,
    now: datetime,
    asset_id: AssetId,
) -> None:
    engagement_id = EngagementId(new_id())
    existing = make_hypothesis(engagement_id, asset_id, now)
    duplicate = replace(existing, id=new_id())
    intent = replace(make_intent(engagement_id, asset_id, now), hypothesis_id=duplicate.id)
    agent = FakeAgent([PlannerProposal(hypotheses=(duplicate,), intents=(intent,))])
    state, service, workspace, engagement, _ = await setup(scope, now, agent, engagement_id)
    async with InMemoryUnitOfWork(state) as uow:
        await uow.hypotheses.add(workspace.id, existing)
        await uow.commit()

    result = await service.run_round(workspace.id, engagement.id, actor="planner", correlation_id=uuid4())

    assert len(result.accepted_intent_ids) == 1
    async with InMemoryUnitOfWork(state) as uow:
        persisted = await uow.intents.get(workspace.id, result.accepted_intent_ids[0])
        await uow.commit()
    assert persisted is not None and persisted.hypothesis_id == existing.id


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_state", [IntentState.COMPLETED, IntentState.FAILED, IntentState.CANCELLED])
async def test_terminal_action_is_not_automatically_repeated(
    scope: Scope,
    now: datetime,
    asset_id: AssetId,
    terminal_state: IntentState,
) -> None:
    engagement_id = EngagementId(new_id())
    attempted = replace(make_intent(engagement_id, asset_id, now), state=terminal_state)
    agent = FakeAgent([PlannerProposal(intents=(make_intent(engagement_id, asset_id, now),))])
    state, service, workspace, engagement, _ = await setup(scope, now, agent, engagement_id)
    async with InMemoryUnitOfWork(state) as uow:
        await uow.intents.add(workspace.id, attempted)
        await uow.commit()

    result = await service.run_round(workspace.id, engagement.id, actor="planner", correlation_id=uuid4())
    repeated = await service.run_round(workspace.id, engagement.id, actor="planner", correlation_id=uuid4())

    assert not result.accepted_intent_ids
    assert result.duplicate_count == 1
    assert not repeated.planner_called
    assert len(agent.contexts) == 1
    async with InMemoryUnitOfWork(state) as uow:
        intents = await uow.intents.list(workspace.id, engagement.id)
        await uow.commit()
    assert len(intents) == 1


@pytest.mark.asyncio
async def test_planning_accepts_at_most_four_intents(scope: Scope, now: datetime, asset_id: AssetId) -> None:
    engagement_id = EngagementId(new_id())
    proposals = [make_intent(engagement_id, asset_id, now, number) for number in range(6)]
    agent = FakeAgent([PlannerProposal(intents=tuple(proposals))])
    _, service, workspace, engagement, _ = await setup(scope, now, agent, engagement_id)

    result = await service.run_round(workspace.id, engagement.id, actor="planner", correlation_id=uuid4())

    assert len(result.accepted_intent_ids) == 4
    assert result.duplicate_count == 2


@pytest.mark.asyncio
async def test_forced_rounds_without_facts_require_strategy_pivot(scope: Scope, now: datetime) -> None:
    agent = FakeAgent([])
    state, service, workspace, engagement, _ = await setup(scope, now, agent)

    for _ in range(3):
        result = await service.run_round(
            workspace.id,
            engagement.id,
            signals=PlanningSignals(force=True),
            actor="planner",
            correlation_id=uuid4(),
        )

    assert agent.contexts[-1].strategy == "alternative"
    assert result.recovery is not None
    planning_states = [record.value for record in state.records["planning"].values()]
    assert len(planning_states) == 1
    assert isinstance(planning_states[0], PlanningState)
    assert planning_states[0].no_progress_rounds == 3


@pytest.mark.asyncio
async def test_goal_and_coverage_evidence_completes_without_llm(
    scope: Scope,
    now: datetime,
    asset_id: AssetId,
) -> None:
    agent = FakeAgent([])
    state, service, workspace, engagement, _ = await setup(scope, now, agent)
    coverage = CoverageRecord.unexplored(
        engagement.id, WebCoverageCell(asset_id, "/orders/1", "GET", "user_a", "authorization")
    )
    async with InMemoryUnitOfWork(state) as uow:
        await uow.coverage.add(workspace.id, coverage)
        await uow.commit()

    first = await service.run_round(workspace.id, engagement.id, actor="planner", correlation_id=uuid4())
    assert first.recovery is not None and first.recovery.action == RecoveryAction.COVER_GAP
    planning = next(iter(state.records["planning"].values())).value
    assert isinstance(planning, PlanningState)

    evidence_id = EvidenceId(new_id())
    covered = coverage.cover((evidence_id,), ObservationBounds(now, now))
    async with InMemoryUnitOfWork(state) as uow:
        await uow.coverage.save(workspace.id, covered, coverage.version)
        await uow.commit()
    await service.record_goal_proof(
        workspace.id,
        engagement.id,
        planning.id,
        planning.version,
        engagement.goals[0].id,
        (evidence_id,),
    )

    completed = await service.run_round(workspace.id, engagement.id, actor="planner", correlation_id=uuid4())

    assert completed.decision.status == CompletionStatus.COMPLETED
    assert not completed.planner_called
    assert len(agent.contexts) == 1


@pytest.mark.asyncio
async def test_planner_cannot_write_another_engagement(scope: Scope, now: datetime, asset_id: AssetId) -> None:
    hypothesis = make_hypothesis(EngagementId(new_id()), asset_id, now)
    agent = FakeAgent([PlannerProposal(hypotheses=(hypothesis,))])
    _, service, workspace, engagement, _ = await setup(scope, now, agent)

    with pytest.raises(InvariantViolation, match="another engagement"):
        await service.run_round(workspace.id, engagement.id, actor="planner", correlation_id=uuid4())


@pytest.mark.asyncio
async def test_shadow_mode_records_telemetry_without_domain_mutations(
    scope: Scope,
    now: datetime,
    asset_id: AssetId,
) -> None:
    engagement_id = EngagementId(new_id())
    agent = FakeAgent(
        [
            PlannerProposal(
                hypotheses=(make_hypothesis(engagement_id, asset_id, now),),
                intents=(make_intent(engagement_id, asset_id, now),),
                model_id="shadow-test",
            )
        ]
    )
    state, _, workspace, engagement, _ = await setup(scope, now, agent, engagement_id)
    from dnoscanner.application.planning import PlanningService

    service = PlanningService(
        lambda: InMemoryUnitOfWork(state),
        FixedClock(now),
        agent,
        shadow_mode=True,
    )
    result = await service.run_round(
        workspace.id,
        engagement.id,
        actor="shadow",
        correlation_id=uuid4(),
    )

    assert result.shadow
    assert result.planner_called
    assert not result.accepted_intent_ids
    assert result.proposal_hypotheses == 1 and result.proposal_intents == 1
    assert result.telemetry is not None and result.telemetry.shadow
    assert not state.records.get("hypothesis")
    assert not state.records.get("intent")
    assert not state.records.get("planning")
    event = next(item for item in state.events if item.event_type == "planning.shadow_completed")
    assert event.payload["model_id"] == "shadow-test"


class LockCheckingAgent(FakeAgent):
    def __init__(self, state: InMemoryState) -> None:
        super().__init__([])
        self.state = state
        self.lock_held: bool | None = None

    async def plan(self, context: PlanningContext) -> PlannerProposal:
        self.lock_held = self.state.lock.locked()
        return await super().plan(context)


class MutatingAgent(FakeAgent):
    def __init__(self, engagement_id: EngagementId, asset_id: AssetId, now: datetime) -> None:
        super().__init__([])
        self.engagement_id = engagement_id
        self.asset_id = asset_id
        self.now = now
        self.state: InMemoryState | None = None
        self.workspace_id: WorkspaceId | None = None

    async def plan(self, context: PlanningContext) -> PlannerProposal:
        assert self.state is not None and self.workspace_id is not None
        async with InMemoryUnitOfWork(self.state) as uow:
            await uow.hypotheses.add(
                self.workspace_id,
                make_hypothesis(context.engagement_id, self.asset_id, self.now),
            )
            await uow.commit()
        return await super().plan(context)


@pytest.mark.asyncio
async def test_planner_is_called_outside_uow_lock(scope: Scope, now: datetime) -> None:
    placeholder = FakeAgent([])
    state, _, workspace, engagement, _ = await setup(scope, now, placeholder)
    agent = LockCheckingAgent(state)
    service = PlanningService(lambda: InMemoryUnitOfWork(state), FixedClock(now), agent)

    await service.run_round(workspace.id, engagement.id, actor="planner", correlation_id=uuid4())

    assert agent.lock_held is False


@pytest.mark.asyncio
async def test_negative_history_signal_changes_planning_state_hash(scope: Scope, now: datetime) -> None:
    agent = FakeAgent([])
    _, service, workspace, engagement, _ = await setup(scope, now, agent)
    await service.run_round(workspace.id, engagement.id, actor="planner", correlation_id=uuid4())
    await service.run_round(workspace.id, engagement.id, actor="planner", correlation_id=uuid4())
    assert len(agent.contexts) == 1

    negative = NegativeResult("example.com", "/orders", "GET", "user_a", (), EvidenceId(new_id()), now)
    result = await service.run_round(
        workspace.id,
        engagement.id,
        signals=PlanningSignals(negative_history=(negative,)),
        actor="planner",
        correlation_id=uuid4(),
    )

    assert result.planner_called
    assert len(agent.contexts) == 2


@pytest.mark.asyncio
async def test_concurrent_mutation_invalidates_planner_snapshot(
    scope: Scope,
    now: datetime,
    asset_id: AssetId,
) -> None:
    engagement_id = EngagementId(new_id())
    agent = MutatingAgent(engagement_id, asset_id, now)
    state, _, workspace, engagement, _ = await setup(scope, now, agent, engagement_id)
    agent.state = state
    agent.workspace_id = workspace.id
    service = PlanningService(lambda: InMemoryUnitOfWork(state), FixedClock(now), agent)

    with pytest.raises(OptimisticConcurrencyError):
        await service.run_round(workspace.id, engagement.id, actor="planner", correlation_id=uuid4())

    assert not state.records.get("planning")
    assert not any(item.event_type == "planning.round_completed" for item in state.events)


@pytest.mark.asyncio
async def test_planner_provider_failure_is_explicitly_degraded(scope: Scope, now: datetime) -> None:
    agent = FakeAgent([PlannerProposal(failure=PlannerFailureKind.UNAVAILABLE)])
    _, service, workspace, engagement, _ = await setup(scope, now, agent)

    result = await service.run_round(workspace.id, engagement.id, actor="planner", correlation_id=uuid4())

    assert result.planner_failure is PlannerFailureKind.UNAVAILABLE
    assert result.decision.status == CompletionStatus.DEGRADED
    assert result.recovery is not None
    assert result.recovery.action == RecoveryAction.REQUEST_CAPABILITY
