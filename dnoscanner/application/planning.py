from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from dnoscanner.application.context import CompiledContext, ContextCompiler
from dnoscanner.application.errors import AggregateNotFound
from dnoscanner.application.unit_of_work import UnitOfWork
from dnoscanner.contracts.context import ContextOptimization, LLMCallTelemetry
from dnoscanner.contracts.events import EventEnvelope
from dnoscanner.domain.budget import BudgetAccount, Usage
from dnoscanner.domain.common import Fingerprint
from dnoscanner.domain.coverage import CoverageRecord
from dnoscanner.domain.engagement import Engagement, EngagementState, Origin
from dnoscanner.domain.errors import InvariantViolation
from dnoscanner.domain.execution import Intent, IntentState
from dnoscanner.domain.hypothesis import Hypothesis, NegativeResult
from dnoscanner.domain.ids import BudgetId, EngagementId, EvidenceId, GoalId, IntentId, PlanningId, WorkspaceId
from dnoscanner.domain.planning import (
    CompletionDecision,
    CompletionPolicy,
    CompletionStatus,
    NoWorkRecovery,
    PlanningState,
    RecoveryAction,
    RecoveryDecision,
)
from dnoscanner.domain.policy import DecisionKind, PolicyEngine
from dnoscanner.ports.agents import AgentRuntime, PlannerProposal
from dnoscanner.ports.artifacts import ArtifactStore
from dnoscanner.ports.clock import Clock
from dnoscanner.telemetry import CoreMetrics


class PlanningSignals(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    pending_async: int = Field(0, ge=0)
    pending_approvals: int = Field(0, ge=0)
    active_leases: int = Field(0, ge=0)
    negative_history: tuple[NegativeResult, ...] = ()
    has_unsearched_artifacts: bool = False
    alternative_strategies_available: bool = True
    providers_available: bool = True
    capability_gaps: tuple[str, ...] = ()
    force: bool = False


class PlanningResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    decision: CompletionDecision
    recovery: RecoveryDecision | None
    planner_called: bool
    accepted_intent_ids: tuple[IntentId, ...]
    duplicate_count: int
    state_hash: Fingerprint
    shadow: bool = False
    telemetry: LLMCallTelemetry | None = None
    proposal_hypotheses: int = Field(0, ge=0)
    proposal_intents: int = Field(0, ge=0)
    optimization: ContextOptimization | None = None


class PlanningService:
    def __init__(
        self,
        uow_factory: Callable[[], UnitOfWork],
        clock: Clock,
        agents: AgentRuntime,
        metrics: CoreMetrics | None = None,
        artifacts: ArtifactStore | None = None,
        context_compiler: ContextCompiler | None = None,
        shadow_mode: bool = False,
    ) -> None:
        self._uow_factory = uow_factory
        self._clock = clock
        self._agents = agents
        self._metrics = metrics or CoreMetrics()
        self._context_compiler = context_compiler or ContextCompiler(artifacts)
        self._shadow_mode = shadow_mode
        self._completion = CompletionPolicy()
        self._recovery = NoWorkRecovery()
        self._policy = PolicyEngine()

    async def record_goal_proof(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        planning_id: PlanningId,
        expected_version: int,
        goal_id: GoalId,
        evidence_ids: tuple[EvidenceId, ...],
    ) -> PlanningState:
        now = self._clock.now()
        async with self._uow_factory() as uow:
            state = await uow.planning.get(workspace_id, planning_id)
            if state is None:
                raise AggregateNotFound("planning", planning_id)
            state = state.record_goal_proof(goal_id, evidence_ids, now)
            await uow.planning.save(workspace_id, state, expected_version)
            await uow.commit()
        return state

    async def record_execution(
        self,
        workspace_id: WorkspaceId,
        planning_id: PlanningId,
        expected_version: int,
        fingerprint: Fingerprint,
        *,
        failed: bool,
        polling: bool,
    ) -> PlanningState:
        now = self._clock.now()
        async with self._uow_factory() as uow:
            state = await uow.planning.get(workspace_id, planning_id)
            if state is None:
                raise AggregateNotFound("planning", planning_id)
            state = state.record_execution(fingerprint, failed=failed, polling=polling, now=now)
            await uow.planning.save(workspace_id, state, expected_version)
            await uow.commit()
        return state

    async def run_round(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        *,
        budget_id: BudgetId | None = None,
        signals: PlanningSignals | None = None,
        actor: str,
        correlation_id: UUID,
    ) -> PlanningResult:
        signals = signals or PlanningSignals()
        now = self._clock.now()
        async with self._uow_factory() as uow:
            engagement = await uow.engagements.get(workspace_id, engagement_id)
            if engagement is None:
                raise AggregateNotFound("engagement", engagement_id)
            if engagement.state != EngagementState.RUNNING:
                decision = CompletionDecision(CompletionStatus.ABORTED, "Engagement is not running")
                return PlanningResult(
                    decision=decision,
                    recovery=None,
                    planner_called=False,
                    accepted_intent_ids=(),
                    duplicate_count=0,
                    state_hash=Fingerprint.create("planning.inactive", {"state": engagement.state.value}),
                )

            states = await uow.planning.list(workspace_id, engagement_id)
            if len(states) > 1:
                raise InvariantViolation("Engagement must have only one planning state")
            state = states[0] if states else PlanningState.create(engagement_id, created_at=now)
            is_new = not states
            coverage = await uow.coverage.list(workspace_id, engagement_id)
            hypotheses = await uow.hypotheses.list(workspace_id, engagement_id)
            intents = await uow.intents.list(workspace_id, engagement_id)
            signals = self._with_execution_signals(intents, signals)
            graphs = await uow.graphs.list(workspace_id, engagement_id)
            budget = await self._budget(uow, workspace_id, engagement_id, budget_id)
            goal_proofs = {proof.goal_id: proof.evidence_ids for proof in state.goal_proofs}
            compiled = await self._context_compiler.compile(
                uow,
                engagement,
                state,
                coverage=coverage,
                hypotheses=hypotheses,
                intents=intents,
                graphs=graphs,
                budget=budget,
                negative_history=signals.negative_history,
                pivot_reasons=state.pivot_reasons(),
            )
            evidence_hash = compiled.evidence_hash
            state_hash = compiled.state_hash
            decision = self._evaluate(
                engagement,
                goal_proofs,
                coverage,
                budget,
                signals,
                completion_requested=False,
            )
            if decision.status == CompletionStatus.COMPLETED:
                return PlanningResult(
                    decision=decision,
                    recovery=None,
                    planner_called=False,
                    accepted_intent_ids=(),
                    duplicate_count=0,
                    state_hash=state_hash,
                )
            if not signals.force and not state.should_plan(state_hash):
                return PlanningResult(
                    decision=decision,
                    recovery=None,
                    planner_called=False,
                    accepted_intent_ids=(),
                    duplicate_count=0,
                    state_hash=state_hash,
                )
            if decision.status in {
                CompletionStatus.BLOCKED,
                CompletionStatus.DEGRADED,
                CompletionStatus.BUDGET_EXHAUSTED,
                CompletionStatus.ABORTED,
            }:
                recovery: RecoveryDecision | None = self._recover(coverage, signals, state.no_progress_rounds)
                return PlanningResult(
                    decision=decision,
                    recovery=recovery,
                    planner_called=False,
                    accepted_intent_ids=(),
                    duplicate_count=0,
                    state_hash=state_hash,
                )

            proposal = await self._agents.plan(compiled.context)
            if self._shadow_mode:
                return await self._shadow_result(
                    uow,
                    workspace_id,
                    engagement,
                    goal_proofs,
                    coverage,
                    budget,
                    signals,
                    state,
                    state_hash,
                    compiled,
                    proposal,
                    actor,
                    correlation_id,
                )
            new_hypotheses, duplicates = self._new_hypotheses(engagement_id, hypotheses, proposal.hypotheses)
            for hypothesis in new_hypotheses:
                await uow.hypotheses.add(workspace_id, hypothesis)
            known_hypotheses = (*hypotheses, *new_hypotheses)
            accepted, intent_duplicates = await self._accept_intents(
                uow,
                workspace_id,
                engagement,
                known_hypotheses,
                intents,
                proposal.intents,
                budget,
                now,
            )
            duplicates += intent_duplicates
            decision = self._evaluate(
                engagement,
                goal_proofs,
                coverage,
                budget,
                signals,
                completion_requested=proposal.completion_requested,
            )
            recovery = None
            if not accepted and decision.status == CompletionStatus.IN_PROGRESS:
                recovery = self._recover(coverage, signals, state.no_progress_rounds)
                if recovery.action in {RecoveryAction.ASK_OPERATOR, RecoveryAction.REQUEST_CAPABILITY}:
                    decision = CompletionDecision(
                        CompletionStatus.BLOCKED,
                        recovery.reason,
                        decision.gaps,
                        decision.blockers,
                    )
            new_facts = state.last_evidence_hash is not None and state.last_evidence_hash != evidence_hash
            state = state.record_round(
                state_hash,
                tuple(intent.id for intent in accepted),
                planner_called=True,
                new_facts=new_facts,
                recovery_action=recovery.action if recovery is not None else None,
                evidence_hash=evidence_hash,
                now=now,
            )
            if is_new:
                await uow.planning.add(workspace_id, state)
            else:
                await uow.planning.save(workspace_id, state, states[0].version)
            await uow.events.append(
                workspace_id,
                EventEnvelope.create(
                    event_type="planning.round_completed",
                    schema_version=1,
                    occurred_at=now,
                    workspace_id=workspace_id,
                    engagement_id=engagement_id,
                    aggregate_type="planning",
                    aggregate_id=state.id,
                    aggregate_version=state.version,
                    actor=actor,
                    correlation_id=correlation_id,
                    payload={
                        "accepted_intents": len(accepted),
                        "duplicates": duplicates,
                        "completion": decision.status.value,
                        "model_id": proposal.model_id,
                        "context_hash": compiled.context.context_hash.value if compiled.context.context_hash else None,
                        "input_tokens": proposal.telemetry.input_tokens if proposal.telemetry else 0,
                        "output_tokens": proposal.telemetry.output_tokens if proposal.telemetry else 0,
                        "context_tokens": compiled.context.token_estimate,
                        "context_token_savings": compiled.optimization.token_savings,
                        "compaction_duration_us": compiled.optimization.duration_us,
                    },
                ),
            )
            await uow.commit()
        self._metrics.context_compiled(compiled.context.token_estimate, len(compiled.context.artifact_slices))
        self._metrics.context_optimized(compiled.optimization)
        self._metrics.planning_round(len(accepted))
        if proposal.telemetry is not None:
            self._metrics.llm_call(proposal.telemetry)
        return PlanningResult(
            decision=decision,
            recovery=recovery,
            planner_called=True,
            accepted_intent_ids=tuple(intent.id for intent in accepted),
            duplicate_count=duplicates,
            state_hash=state_hash,
            telemetry=proposal.telemetry,
            proposal_hypotheses=len(proposal.hypotheses),
            proposal_intents=len(proposal.intents),
            optimization=compiled.optimization,
        )

    async def _shadow_result(
        self,
        uow: UnitOfWork,
        workspace_id: WorkspaceId,
        engagement: Engagement,
        goal_proofs: dict[GoalId, tuple[EvidenceId, ...]],
        coverage: tuple[CoverageRecord, ...],
        budget: BudgetAccount | None,
        signals: PlanningSignals,
        state: PlanningState,
        state_hash: Fingerprint,
        compiled: CompiledContext,
        proposal: PlannerProposal,
        actor: str,
        correlation_id: UUID,
    ) -> PlanningResult:
        existing_hypotheses = await uow.hypotheses.list(workspace_id, engagement.id)
        new_hypotheses, duplicates = self._new_hypotheses(engagement.id, existing_hypotheses, proposal.hypotheses)
        hypothesis_ids = {hypothesis.id for hypothesis in (*existing_hypotheses, *new_hypotheses)}
        existing_intents = await uow.intents.list(workspace_id, engagement.id)
        for intent in proposal.intents:
            if intent.engagement_id != engagement.id:
                raise InvariantViolation("Planner proposed an intent for another engagement")
            if intent.hypothesis_id is not None and intent.hypothesis_id not in hypothesis_ids:
                raise InvariantViolation("Intent references an unknown hypothesis")
            if self._is_duplicate(intent, existing_intents):
                duplicates += 1
        decision = self._evaluate(
            engagement,
            goal_proofs,
            coverage,
            budget,
            signals,
            completion_requested=proposal.completion_requested,
        )
        recovery = self._recover(coverage, signals, state.no_progress_rounds) if not proposal.intents else None
        telemetry = proposal.telemetry or LLMCallTelemetry(
            model_id=proposal.model_id,
            state_hash=state_hash,
            context_hash=compiled.context.context_hash or state_hash,
            compiler_version=compiled.context.compiler_version,
            prompt_version=compiled.context.prompt_version,
            section_bytes=tuple(
                (item.name, len(item.content_json.encode("utf-8"))) for item in compiled.context.sections
            ),
            validated_outcome="proposal",
            shadow=True,
        )
        if not telemetry.shadow:
            telemetry = telemetry.model_copy(update={"shadow": True})
        await uow.events.append(
            workspace_id,
            EventEnvelope.create(
                event_type="planning.shadow_completed",
                schema_version=1,
                occurred_at=self._clock.now(),
                workspace_id=workspace_id,
                engagement_id=engagement.id,
                aggregate_type="planning",
                aggregate_id=state.id,
                aggregate_version=state.version,
                actor=actor,
                correlation_id=correlation_id,
                payload={
                    "proposal_hypotheses": len(proposal.hypotheses),
                    "proposal_intents": len(proposal.intents),
                    "duplicates": duplicates,
                    "completion": decision.status.value,
                    "model_id": proposal.model_id,
                    "state_hash": state_hash.value,
                    "context_hash": telemetry.context_hash.value,
                    "input_tokens": telemetry.input_tokens,
                    "output_tokens": telemetry.output_tokens,
                    "cost_minor": telemetry.cost_minor,
                    "context_tokens": compiled.context.token_estimate,
                    "context_token_savings": compiled.optimization.token_savings,
                    "compaction_duration_us": compiled.optimization.duration_us,
                },
            ),
        )
        await uow.commit()
        self._metrics.context_compiled(compiled.context.token_estimate, len(compiled.context.artifact_slices))
        self._metrics.context_optimized(compiled.optimization)
        self._metrics.llm_call(telemetry)
        return PlanningResult(
            decision=decision,
            recovery=recovery,
            planner_called=True,
            accepted_intent_ids=(),
            duplicate_count=duplicates,
            state_hash=state_hash,
            shadow=True,
            telemetry=telemetry,
            proposal_hypotheses=len(proposal.hypotheses),
            proposal_intents=len(proposal.intents),
            optimization=compiled.optimization,
        )

    async def _accept_intents(
        self,
        uow: UnitOfWork,
        workspace_id: WorkspaceId,
        engagement: Engagement,
        hypotheses: tuple[Hypothesis, ...],
        existing: tuple[Intent, ...],
        proposed: tuple[Intent, ...],
        budget: BudgetAccount | None,
        now: datetime,
    ) -> tuple[tuple[Intent, ...], int]:
        accepted: list[Intent] = []
        duplicates = 0
        hypothesis_ids = {hypothesis.id for hypothesis in hypotheses}
        for index, intent in enumerate(proposed):
            if len(accepted) == 4:
                duplicates += len(proposed) - index
                break
            if intent.engagement_id != engagement.id:
                raise InvariantViolation("Planner proposed an intent for another engagement")
            if intent.hypothesis_id is not None and intent.hypothesis_id not in hypothesis_ids:
                raise InvariantViolation("Intent references an unknown hypothesis")
            if self._is_duplicate(intent, (*existing, *accepted)):
                duplicates += 1
                continue
            origin = self._origin(intent)
            decision = self._policy.evaluate(intent.action, engagement.scope, now, origin=origin)
            if decision.kind == DecisionKind.DENY:
                duplicates += 1
                continue
            if budget is not None and not budget.settled.add(budget.reserved).add(Usage(actions=1)).fits(budget.limits):
                break
            accepted_intent = intent.accept(now)
            await uow.intents.add(workspace_id, accepted_intent)
            accepted.append(accepted_intent)
        return tuple(accepted), duplicates

    def _with_execution_signals(self, intents: tuple[Intent, ...], signals: PlanningSignals) -> PlanningSignals:
        accepted = sum(intent.state == IntentState.ACCEPTED for intent in intents)
        leased = sum(intent.state in {IntentState.LEASED, IntentState.DISPATCHED} for intent in intents)
        return signals.model_copy(
            update={
                "pending_async": signals.pending_async + accepted,
                "active_leases": signals.active_leases + leased,
            }
        )

    def _new_hypotheses(
        self,
        engagement_id: EngagementId,
        existing: tuple[Hypothesis, ...],
        proposed: tuple[Hypothesis, ...],
    ) -> tuple[tuple[Hypothesis, ...], int]:
        if any(hypothesis.engagement_id != engagement_id for hypothesis in proposed):
            raise InvariantViolation("Planner proposed a hypothesis for another engagement")
        keys = {hypothesis.dedup_key for hypothesis in existing}
        new = []
        duplicates = 0
        for hypothesis in proposed:
            if hypothesis.dedup_key in keys:
                duplicates += 1
                continue
            keys.add(hypothesis.dedup_key)
            new.append(hypothesis)
        return tuple(new), duplicates

    def _is_duplicate(self, candidate: Intent, existing: tuple[Intent, ...]) -> bool:
        candidate_assets = set(candidate.asset_ids)
        return any(
            intent.state not in {IntentState.COMPLETED, IntentState.FAILED, IntentState.CANCELLED}
            and intent.action.fingerprint == candidate.action.fingerprint
            and set(intent.asset_ids) == candidate_assets
            for intent in existing
        )

    def _origin(self, intent: Intent) -> Origin | None:
        if intent.action.target.startswith(("http://", "https://")):
            return Origin.parse(intent.action.target)
        return None

    def _recover(
        self, coverage: tuple[CoverageRecord, ...], signals: PlanningSignals, no_progress: int
    ) -> RecoveryDecision:
        return self._recovery.recover(
            pending_async=signals.pending_async,
            pending_approvals=signals.pending_approvals,
            active_leases=signals.active_leases,
            coverage=coverage,
            has_negative_results=bool(signals.negative_history),
            has_unsearched_artifacts=signals.has_unsearched_artifacts,
            alternative_strategies_available=signals.alternative_strategies_available,
            capability_gaps=signals.capability_gaps,
            no_progress_rounds=no_progress,
        )

    def _evaluate(
        self,
        engagement: Engagement,
        goal_proofs: dict[GoalId, tuple[EvidenceId, ...]],
        coverage: tuple[CoverageRecord, ...],
        budget: BudgetAccount | None,
        signals: PlanningSignals,
        *,
        completion_requested: bool,
    ) -> CompletionDecision:
        return self._completion.evaluate(
            engagement,
            goal_proofs,
            coverage,
            budget=budget,
            pending_async=signals.pending_async,
            pending_approvals=signals.pending_approvals,
            active_leases=signals.active_leases,
            providers_available=signals.providers_available,
            capability_gaps=signals.capability_gaps,
            completion_requested=completion_requested,
        )

    async def _budget(
        self,
        uow: UnitOfWork,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        budget_id: BudgetId | None,
    ) -> BudgetAccount | None:
        if budget_id is not None:
            budget = await uow.budgets.get(workspace_id, budget_id)
            if budget is None:
                raise AggregateNotFound("budget", budget_id)
            return budget
        budgets = await uow.budgets.list(workspace_id, engagement_id)
        if len(budgets) > 1:
            raise InvariantViolation("Engagement must have only one budget account")
        return budgets[0] if budgets else None
