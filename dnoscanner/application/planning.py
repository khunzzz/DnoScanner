from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from dnoscanner.application.context import CompiledContext, ContextCompiler
from dnoscanner.application.errors import AggregateNotFound, OptimisticConcurrencyError
from dnoscanner.application.findings import FindingService
from dnoscanner.application.target_profile import TargetProfileService
from dnoscanner.application.unit_of_work import UnitOfWork
from dnoscanner.contracts.context import ContextOptimization, LLMCallTelemetry
from dnoscanner.contracts.events import EventEnvelope
from dnoscanner.contracts.traffic import ReplayMode, RequestTemplate
from dnoscanner.domain.budget import BudgetAccount, Usage
from dnoscanner.domain.common import Fingerprint, deterministic_id
from dnoscanner.domain.coverage import CoverageRecord, CoverageState, WebCoverageCell
from dnoscanner.domain.engagement import Engagement, EngagementState, Origin
from dnoscanner.domain.errors import InvariantViolation
from dnoscanner.domain.execution import ActionSpec, Intent, IntentState
from dnoscanner.domain.graphs import DomainGraph
from dnoscanner.domain.hypothesis import Hypothesis, NegativeResult
from dnoscanner.domain.ids import (
    AssetId,
    BudgetId,
    EngagementId,
    EvidenceId,
    FindingId,
    GoalId,
    HypothesisId,
    IntentId,
    PlanningId,
    WorkspaceId,
)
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
from dnoscanner.ports.agents import AgentRuntime, PlannerFailureKind, PlannerProposal
from dnoscanner.ports.artifacts import ArtifactStore
from dnoscanner.ports.clock import Clock
from dnoscanner.telemetry import CoreMetrics, bind_log_context

logger = logging.getLogger(__name__)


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


@dataclass(frozen=True, slots=True)
class _RoundSnapshot:
    engagement: Engagement
    state: PlanningState
    is_new: bool
    coverage: tuple[CoverageRecord, ...]
    templates: tuple[RequestTemplate, ...]
    hypotheses: tuple[Hypothesis, ...]
    intents: tuple[Intent, ...]
    graphs: tuple[DomainGraph, ...]
    budget: BudgetAccount | None
    signals: PlanningSignals
    input_signals: PlanningSignals
    compiled: CompiledContext


class PlanningResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    decision: CompletionDecision
    recovery: RecoveryDecision | None
    planner_called: bool
    accepted_intent_ids: tuple[IntentId, ...]
    duplicate_count: int
    candidate_finding_ids: tuple[FindingId, ...] = ()
    state_hash: Fingerprint
    shadow: bool = False
    telemetry: LLMCallTelemetry | None = None
    proposal_hypotheses: int = Field(0, ge=0)
    proposal_intents: int = Field(0, ge=0)
    proposal_findings: int = Field(0, ge=0)
    optimization: ContextOptimization | None = None
    planner_failure: PlannerFailureKind | None = None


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
        action_kinds: tuple[str, ...] = (),
        target_profiles: TargetProfileService | None = None,
    ) -> None:
        self._uow_factory = uow_factory
        self._clock = clock
        self._agents = agents
        self._metrics = metrics or CoreMetrics()
        self._context_compiler = context_compiler or ContextCompiler(artifacts, action_kinds=action_kinds)
        self._shadow_mode = shadow_mode
        self._completion = CompletionPolicy()
        self._recovery = NoWorkRecovery()
        self._policy = PolicyEngine()
        self._findings = FindingService(uow_factory, clock)
        self._target_profiles = target_profiles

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
        input_signals = signals or PlanningSignals()
        with bind_log_context(engagement_id=engagement_id, correlation_id=correlation_id):
            if self._target_profiles is not None:
                await self._target_profiles.refresh(
                    workspace_id,
                    engagement_id,
                    actor=actor,
                    correlation_id=correlation_id,
                )
            snapshot = await self._load_snapshot(workspace_id, engagement_id, budget_id, input_signals)
            decision = self._evaluate(
                snapshot.engagement,
                {proof.goal_id: proof.evidence_ids for proof in snapshot.state.goal_proofs},
                snapshot.coverage,
                snapshot.budget,
                snapshot.signals,
                completion_requested=False,
            )
            if snapshot.engagement.state != EngagementState.RUNNING:
                logger.info(
                    "planning round skipped: engagement not running", extra={"state": snapshot.engagement.state.value}
                )
                return self._inactive_result(snapshot)
            if decision.status == CompletionStatus.COMPLETED:
                self._metrics.planning_skipped("completed")
                logger.info("planning round skipped: goals completed")
                return self._early_result(snapshot, decision)
            if not snapshot.signals.force and not snapshot.state.should_plan(snapshot.compiled.state_hash):
                self._metrics.planning_skipped("unchanged_state")
                logger.info("planning round skipped: unchanged state")
                return self._early_result(snapshot, decision)
            if decision.status in {
                CompletionStatus.BLOCKED,
                CompletionStatus.DEGRADED,
                CompletionStatus.BUDGET_EXHAUSTED,
                CompletionStatus.ABORTED,
            }:
                recovery = self._recover(snapshot.coverage, snapshot.signals, snapshot.state.no_progress_rounds)
                logger.info("planning round skipped: recovery decision", extra={"status": decision.status.value})
                return self._early_result(snapshot, decision, recovery)

            if not self._shadow_mode:
                proposal = self._coverage_first_proposal(snapshot)
                if proposal.intents:
                    async with self._uow_factory() as uow:
                        current = await self._read_snapshot(uow, workspace_id, engagement_id, budget_id, input_signals)
                        self._assert_current(snapshot, current)
                        result = await self._apply_proposal(
                            uow,
                            current,
                            proposal,
                            actor,
                            correlation_id,
                            planner_called=False,
                        )
                    result = result.model_copy(update={"telemetry": None})
                    self._record_metrics(current.compiled, result)
                    logger.info(
                        "planning round completed deterministically",
                        extra={
                            "mode": "coverage-first",
                            "accepted_intents": len(result.accepted_intent_ids),
                            "duplicates": result.duplicate_count,
                        },
                    )
                    return result

            await self._planning_started(snapshot, actor, correlation_id)
            logger.info("planning LLM round started", extra={"shadow": self._shadow_mode})
            proposal = await self._agents.plan(snapshot.compiled.context)
            if (
                proposal.failure is None
                and not proposal.hypotheses
                and not proposal.intents
                and not proposal.findings
                and not proposal.completion_requested
            ):
                proposal = proposal.model_copy(update={"failure": PlannerFailureKind.EMPTY})
            async with self._uow_factory() as uow:
                current = await self._read_snapshot(uow, workspace_id, engagement_id, budget_id, input_signals)
                self._assert_current(snapshot, current)
                if self._shadow_mode:
                    shadow = await self._shadow_result(
                        uow,
                        workspace_id,
                        current.engagement,
                        {proof.goal_id: proof.evidence_ids for proof in current.state.goal_proofs},
                        current.coverage,
                        current.budget,
                        current.signals,
                        current.state,
                        current.compiled.state_hash,
                        current.compiled,
                        proposal,
                        actor,
                        correlation_id,
                    )
                    if shadow.planner_failure is not None:
                        logger.warning(
                            "planning shadow round failed",
                            extra={
                                "planner_failure": shadow.planner_failure.value,
                                "failure_reason": shadow.telemetry.failure_reason if shadow.telemetry else None,
                            },
                        )
                    return shadow
                result = await self._apply_proposal(uow, current, proposal, actor, correlation_id)
            self._record_metrics(current.compiled, result)
            if result.planner_failure is not None:
                logger.warning(
                    "planning round degraded by planner failure",
                    extra={
                        "planner_failure": result.planner_failure.value,
                        "failure_reason": result.telemetry.failure_reason if result.telemetry else None,
                    },
                )
            else:
                logger.info(
                    "planning round completed",
                    extra={
                        "status": result.decision.status.value,
                        "planner_called": result.planner_called,
                        "accepted_intents": len(result.accepted_intent_ids),
                        "duplicates": result.duplicate_count,
                        "candidate_findings": len(result.candidate_finding_ids),
                    },
                )
            return result

    async def _planning_started(
        self,
        snapshot: _RoundSnapshot,
        actor: str,
        correlation_id: UUID,
    ) -> None:
        async with self._uow_factory() as uow:
            await uow.events.append(
                snapshot.engagement.workspace_id,
                EventEnvelope.create(
                    event_type="planning.started",
                    schema_version=1,
                    occurred_at=self._clock.now(),
                    workspace_id=snapshot.engagement.workspace_id,
                    engagement_id=snapshot.engagement.id,
                    aggregate_type="planning",
                    aggregate_id=snapshot.state.id,
                    aggregate_version=snapshot.state.version,
                    actor=actor,
                    correlation_id=correlation_id,
                    payload={"completion": "started", "state_hash": snapshot.compiled.state_hash.value},
                ),
            )
            await uow.commit()

    async def _load_snapshot(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        budget_id: BudgetId | None,
        signals: PlanningSignals,
    ) -> _RoundSnapshot:
        async with self._uow_factory() as uow:
            snapshot = await self._read_snapshot(uow, workspace_id, engagement_id, budget_id, signals)
            await uow.commit()
        return snapshot

    async def _read_snapshot(
        self,
        uow: UnitOfWork,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        budget_id: BudgetId | None,
        input_signals: PlanningSignals,
    ) -> _RoundSnapshot:
        engagement = await uow.engagements.get(workspace_id, engagement_id)
        if engagement is None:
            raise AggregateNotFound("engagement", engagement_id)
        states = await uow.planning.list(workspace_id, engagement_id)
        if len(states) > 1:
            raise InvariantViolation("Engagement must have only one planning state")
        now = self._clock.now()
        state = states[0] if states else PlanningState.create(engagement_id, created_at=now)
        coverage = await uow.coverage.list(workspace_id, engagement_id)
        templates = await uow.request_templates.list(workspace_id, engagement_id)
        hypotheses = await uow.hypotheses.list(workspace_id, engagement_id)
        intents = await uow.intents.list(workspace_id, engagement_id)
        signals = self._with_execution_signals(intents, input_signals)
        graphs = await uow.graphs.list(workspace_id, engagement_id)
        budget = await self._budget(uow, workspace_id, engagement_id, budget_id)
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
            signal_state=signals.model_dump(mode="json", exclude={"force"}),
        )
        return _RoundSnapshot(
            engagement=engagement,
            state=state,
            is_new=not states,
            coverage=coverage,
            templates=templates,
            hypotheses=hypotheses,
            intents=intents,
            graphs=graphs,
            budget=budget,
            signals=signals,
            input_signals=input_signals,
            compiled=compiled,
        )

    def _assert_current(self, expected: _RoundSnapshot, current: _RoundSnapshot) -> None:
        if expected.compiled.state_hash != current.compiled.state_hash:
            raise OptimisticConcurrencyError("planning", expected.state.id, expected.state.version)

    def _inactive_result(self, snapshot: _RoundSnapshot) -> PlanningResult:
        decision = CompletionDecision(CompletionStatus.ABORTED, "Engagement is not running")
        return PlanningResult(
            decision=decision,
            recovery=None,
            planner_called=False,
            accepted_intent_ids=(),
            duplicate_count=0,
            state_hash=Fingerprint.create("planning.inactive", {"state": snapshot.engagement.state.value}),
        )

    def _early_result(
        self,
        snapshot: _RoundSnapshot,
        decision: CompletionDecision,
        recovery: RecoveryDecision | None = None,
    ) -> PlanningResult:
        return PlanningResult(
            decision=decision,
            recovery=recovery,
            planner_called=False,
            accepted_intent_ids=(),
            duplicate_count=0,
            state_hash=snapshot.compiled.state_hash,
            optimization=snapshot.compiled.optimization,
        )

    async def _apply_proposal(
        self,
        uow: UnitOfWork,
        snapshot: _RoundSnapshot,
        proposal: PlannerProposal,
        actor: str,
        correlation_id: UUID,
        planner_called: bool = True,
    ) -> PlanningResult:
        now = self._clock.now()
        engagement = snapshot.engagement
        state = snapshot.state
        compiled = snapshot.compiled
        new_hypotheses, duplicates = self._new_hypotheses(engagement.id, snapshot.hypotheses, proposal.hypotheses)
        for hypothesis in new_hypotheses:
            await uow.hypotheses.add(snapshot.engagement.workspace_id, hypothesis)
        known_hypotheses = (*snapshot.hypotheses, *new_hypotheses)
        aliases = self._hypothesis_aliases(snapshot.hypotheses, new_hypotheses, proposal.hypotheses)
        proposed_intents = tuple(
            replace(
                intent,
                hypothesis_id=aliases.get(intent.hypothesis_id, intent.hypothesis_id)
                if intent.hypothesis_id is not None
                else None,
            )
            for intent in proposal.intents
        )
        accepted, intent_duplicates = await self._accept_intents(
            uow,
            engagement.workspace_id,
            engagement,
            known_hypotheses,
            snapshot.intents,
            proposed_intents,
            snapshot.budget,
            now,
        )
        duplicates += intent_duplicates
        candidate_finding_ids = []
        for candidate in proposal.findings:
            finding, created = await self._findings.submit_in_transaction(
                uow,
                engagement.workspace_id,
                candidate.finding,
                candidate.evidence,
                actor=actor,
                correlation_id=correlation_id,
            )
            if created:
                candidate_finding_ids.append(finding.id)
            else:
                duplicates += 1
        decision = self._evaluate(
            engagement,
            {proof.goal_id: proof.evidence_ids for proof in state.goal_proofs},
            snapshot.coverage,
            snapshot.budget,
            snapshot.signals,
            completion_requested=proposal.completion_requested,
        )
        recovery = None
        if proposal.failure in {
            PlannerFailureKind.UNAVAILABLE,
            PlannerFailureKind.TIMEOUT,
            PlannerFailureKind.SCHEMA_INVALID,
        }:
            decision = CompletionDecision(
                CompletionStatus.DEGRADED,
                f"Planner failed: {proposal.failure.value}",
                decision.gaps,
                decision.blockers,
            )
            recovery = RecoveryDecision(RecoveryAction.REQUEST_CAPABILITY, "Planner provider requires recovery")
        elif not accepted and not proposal.findings and decision.status == CompletionStatus.IN_PROGRESS:
            recovery = self._recover(snapshot.coverage, snapshot.signals, state.no_progress_rounds)
            if recovery.action in {RecoveryAction.ASK_OPERATOR, RecoveryAction.REQUEST_CAPABILITY}:
                decision = CompletionDecision(
                    CompletionStatus.BLOCKED,
                    recovery.reason,
                    decision.gaps,
                    decision.blockers,
                )
        new_facts = state.last_evidence_hash is not None and state.last_evidence_hash != compiled.evidence_hash
        state = state.record_round(
            compiled.state_hash,
            tuple(intent.id for intent in accepted),
            planner_called=planner_called,
            new_facts=new_facts,
            recovery_action=recovery.action if recovery is not None else None,
            evidence_hash=compiled.evidence_hash,
            now=now,
        )
        if snapshot.is_new:
            await uow.planning.add(engagement.workspace_id, state)
        else:
            await uow.planning.save(engagement.workspace_id, state, snapshot.state.version)
        await uow.events.append(
            engagement.workspace_id,
            EventEnvelope.create(
                event_type="planning.round_completed",
                schema_version=1,
                occurred_at=now,
                workspace_id=engagement.workspace_id,
                engagement_id=engagement.id,
                aggregate_type="planning",
                aggregate_id=state.id,
                aggregate_version=state.version,
                actor=actor,
                correlation_id=correlation_id,
                payload={
                    "accepted_intents": len(accepted),
                    "candidate_findings": len(candidate_finding_ids),
                    "proposal_hypotheses": len(proposal.hypotheses),
                    "proposal_intents": len(proposal.intents),
                    "proposal_findings": len(proposal.findings),
                    "duplicates": duplicates,
                    "completion": decision.status.value,
                    "reason": decision.reason,
                    "model_id": proposal.model_id,
                    "planner_failure": proposal.failure.value if proposal.failure is not None else None,
                    "context_hash": compiled.context.context_hash.value if compiled.context.context_hash else None,
                    "input_tokens": proposal.telemetry.input_tokens if proposal.telemetry else 0,
                    "output_tokens": proposal.telemetry.output_tokens if proposal.telemetry else 0,
                    "cache_read_tokens": proposal.telemetry.cache_read_tokens if proposal.telemetry else 0,
                    "cache_write_tokens": proposal.telemetry.cache_write_tokens if proposal.telemetry else 0,
                    "duration_ms": proposal.telemetry.duration_ms if proposal.telemetry else 0,
                    "failure_reason": proposal.telemetry.failure_reason if proposal.telemetry else None,
                    "context_tokens": compiled.context.token_estimate,
                    "context_token_savings": compiled.optimization.token_savings,
                    "compaction_duration_us": compiled.optimization.duration_us,
                },
            ),
        )
        await uow.commit()
        return PlanningResult(
            decision=decision,
            recovery=recovery,
            planner_called=planner_called,
            accepted_intent_ids=tuple(intent.id for intent in accepted),
            duplicate_count=duplicates,
            candidate_finding_ids=tuple(candidate_finding_ids),
            state_hash=compiled.state_hash,
            telemetry=proposal.telemetry,
            proposal_hypotheses=len(proposal.hypotheses),
            proposal_intents=len(proposal.intents),
            proposal_findings=len(proposal.findings),
            optimization=compiled.optimization,
            planner_failure=proposal.failure,
        )

    def _record_metrics(self, compiled: CompiledContext, result: PlanningResult) -> None:
        self._metrics.context_compiled(compiled.context.token_estimate, len(compiled.context.artifact_slices))
        self._metrics.context_optimized(compiled.optimization)
        self._metrics.planning_round(len(result.accepted_intent_ids))
        if result.telemetry is not None:
            self._metrics.llm_call(result.telemetry)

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
        aliases = self._hypothesis_aliases(existing_hypotheses, new_hypotheses, proposal.hypotheses)
        proposed_intents = tuple(
            replace(
                intent,
                hypothesis_id=aliases.get(intent.hypothesis_id, intent.hypothesis_id)
                if intent.hypothesis_id is not None
                else None,
            )
            for intent in proposal.intents
        )
        existing_intents = await uow.intents.list(workspace_id, engagement.id)
        for intent in proposed_intents:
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
        if proposal.failure in {
            PlannerFailureKind.UNAVAILABLE,
            PlannerFailureKind.TIMEOUT,
            PlannerFailureKind.SCHEMA_INVALID,
        }:
            decision = CompletionDecision(
                CompletionStatus.DEGRADED,
                f"Planner failed: {proposal.failure.value}",
                decision.gaps,
                decision.blockers,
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
                    "proposal_findings": len(proposal.findings),
                    "duplicates": duplicates,
                    "completion": decision.status.value,
                    "reason": decision.reason,
                    "model_id": proposal.model_id,
                    "planner_failure": proposal.failure.value if proposal.failure is not None else None,
                    "failure_reason": telemetry.failure_reason,
                    "cache_read_tokens": telemetry.cache_read_tokens,
                    "cache_write_tokens": telemetry.cache_write_tokens,
                    "duration_ms": telemetry.duration_ms,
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
            proposal_findings=len(proposal.findings),
            optimization=compiled.optimization,
            planner_failure=proposal.failure,
        )

    def _coverage_first_proposal(self, snapshot: _RoundSnapshot) -> PlannerProposal:
        now = self._clock.now()
        available = {action.kind for action in snapshot.compiled.context.actions}
        candidates: list[Intent] = []
        template_origins = {template.origin.key for template in snapshot.templates}
        if "browser.capture" in available:
            for origin in snapshot.engagement.scope.origins:
                if origin.key in template_origins:
                    continue
                asset_id = AssetId(deterministic_id("dnoscanner.asset.v1", (str(snapshot.engagement.id), origin.key)))
                intent = Intent.propose(
                    snapshot.engagement.id,
                    ActionSpec.create(
                        "browser.capture",
                        origin.key,
                        {
                            "path": "/",
                            "role": "anonymous",
                            "full_page": True,
                            "trace": False,
                            "timeout_seconds": 30,
                            "max_requests": 20,
                            "evidence_role": "context",
                        },
                    ),
                    (asset_id,),
                    created_at=now,
                )
                if not self._is_duplicate(intent, (*snapshot.intents, *candidates)):
                    candidates.append(intent)
                if len(candidates) == 4:
                    break
        if candidates:
            return PlannerProposal(intents=tuple(candidates), model_id="coverage-first-v1")

        coverage_by_cell = {record.cell: record for record in snapshot.coverage}
        for template in sorted(
            snapshot.templates,
            key=lambda item: (item.origin.key, item.path, item.method, str(item.id)),
        ):
            if not self._is_baseline_template(template):
                continue
            asset_id = AssetId(
                deterministic_id("dnoscanner.asset.v1", (str(snapshot.engagement.id), template.origin.key))
            )
            cell = WebCoverageCell(asset_id, template.path, template.method, template.source_role, "unassessed")
            coverage = coverage_by_cell.get(cell)
            if coverage is None or coverage.state != CoverageState.UNEXPLORED:
                continue
            intent = Intent.propose(
                snapshot.engagement.id,
                ActionSpec.create(
                    "http.request",
                    template.origin.key,
                    {
                        "template_id": str(template.id),
                        "role": template.source_role,
                        "replay_mode": ReplayMode.BASELINE.value,
                        "noise_profile": "passive",
                    },
                    side_effecting=template.side_effecting,
                ),
                (asset_id,),
                created_at=now,
            )
            if not self._is_duplicate(intent, (*snapshot.intents, *candidates)):
                candidates.append(intent)
            if len(candidates) == 4:
                break
        return PlannerProposal(intents=tuple(candidates), model_id="coverage-first-v1")

    @staticmethod
    def _is_baseline_template(template: RequestTemplate) -> bool:
        if template.method in {"GET", "HEAD", "OPTIONS"}:
            return True
        return template.method == "POST" and template.body is not None and template.body.artifact.role == "browser.form"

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

    @staticmethod
    def _hypothesis_aliases(
        existing: tuple[Hypothesis, ...],
        new: tuple[Hypothesis, ...],
        proposed: tuple[Hypothesis, ...],
    ) -> dict[HypothesisId, HypothesisId]:
        canonical: dict[Fingerprint, HypothesisId] = {}
        for hypothesis in (*existing, *new):
            canonical.setdefault(hypothesis.dedup_key, hypothesis.id)
        return {
            hypothesis.id: canonical[hypothesis.dedup_key]
            for hypothesis in proposed
            if hypothesis.dedup_key in canonical
        }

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
            intent.action.fingerprint == candidate.action.fingerprint and set(intent.asset_ids) == candidate_assets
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
