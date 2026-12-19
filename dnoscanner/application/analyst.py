from __future__ import annotations

from collections.abc import Callable
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from dnoscanner.application.context import ContextCompiler
from dnoscanner.application.errors import AggregateNotFound
from dnoscanner.application.unit_of_work import UnitOfWork
from dnoscanner.contracts.context import LLMCallTelemetry
from dnoscanner.contracts.events import EventEnvelope
from dnoscanner.domain.brief import EngagementBrief
from dnoscanner.domain.errors import InvariantViolation
from dnoscanner.domain.ids import AssetId, EngagementId, WorkspaceId
from dnoscanner.domain.planning import PlanningState
from dnoscanner.ports.agents import PlanningContext
from dnoscanner.ports.analyst import AnalystResult, AnalystRuntime
from dnoscanner.ports.clock import Clock
from dnoscanner.telemetry import CoreMetrics


class BriefResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    brief: EngagementBrief
    duplicate: bool
    telemetry: LLMCallTelemetry | None = None


class EngagementAnalystService:
    def __init__(
        self,
        uow_factory: Callable[[], UnitOfWork],
        runtime: AnalystRuntime,
        compiler: ContextCompiler,
        clock: Clock,
        *,
        metrics: CoreMetrics | None = None,
    ) -> None:
        self._uow_factory = uow_factory
        self._runtime = runtime
        self._compiler = compiler
        self._clock = clock
        self._metrics = metrics or CoreMetrics()

    async def run(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        *,
        actor: str,
        correlation_id: UUID,
    ) -> BriefResult:
        async with self._uow_factory() as uow:
            engagement = await uow.engagements.get(workspace_id, engagement_id)
            if engagement is None:
                raise AggregateNotFound("engagement", engagement_id)
            existing = await uow.briefs.list(workspace_id, engagement_id)
            current = max(existing, key=lambda item: item.updated_at) if existing else None
            compiled = await self._compiler.compile(
                uow,
                engagement,
                PlanningState.create(engagement_id, created_at=self._clock.now()),
                coverage=await uow.coverage.list(workspace_id, engagement_id),
                hypotheses=await uow.hypotheses.list(workspace_id, engagement_id),
                intents=await uow.intents.list(workspace_id, engagement_id),
                graphs=await uow.graphs.list(workspace_id, engagement_id),
                budget=None,
                negative_history=(),
                pivot_reasons=(),
                include_brief=False,
            )
            if current is not None and current.source_state_hash == compiled.state_hash.value:
                return BriefResult(brief=current, duplicate=True)
            await uow.events.append(
                workspace_id,
                EventEnvelope.create(
                    event_type="brief.started",
                    schema_version=1,
                    occurred_at=self._clock.now(),
                    workspace_id=workspace_id,
                    engagement_id=engagement_id,
                    aggregate_type="brief",
                    aggregate_id=current.id if current is not None else engagement_id,
                    aggregate_version=current.version if current is not None else 1,
                    actor=actor,
                    correlation_id=correlation_id,
                    payload={"state_hash": compiled.state_hash.value},
                ),
            )
            await uow.commit()
            proposal = await self._runtime.analyze(compiled.context)
            self._validate(compiled.context, proposal)
            now = self._clock.now()
            high_value_assets = tuple(AssetId(item) for item in proposal.high_value_assets)
            if current is None:
                brief = EngagementBrief.create(
                    engagement_id,
                    proposal.business_summary,
                    proposal.critical_operations,
                    proposal.roles,
                    high_value_assets,
                    proposal.abuse_cases,
                    proposal.unknowns,
                    proposal.research_queue,
                    compiled.state_hash.value,
                    proposal.model_id,
                    created_at=now,
                )
                await uow.briefs.add(workspace_id, brief)
            else:
                brief = current.refresh(
                    proposal.business_summary,
                    proposal.critical_operations,
                    proposal.roles,
                    high_value_assets,
                    proposal.abuse_cases,
                    proposal.unknowns,
                    proposal.research_queue,
                    compiled.state_hash.value,
                    proposal.model_id,
                    now,
                )
                await uow.briefs.save(workspace_id, brief, current.version)
            await uow.events.append(
                workspace_id,
                EventEnvelope.create(
                    event_type="brief.updated",
                    schema_version=1,
                    occurred_at=now,
                    workspace_id=workspace_id,
                    engagement_id=engagement_id,
                    aggregate_type="brief",
                    aggregate_id=brief.id,
                    aggregate_version=brief.version,
                    actor=actor,
                    correlation_id=correlation_id,
                    payload={
                        "state_hash": compiled.state_hash.value,
                        "model_id": proposal.model_id,
                        "abuse_cases": len(brief.abuse_cases),
                        "unknowns": len(brief.unknowns),
                        "research_tasks": len(brief.research_queue),
                        "input_tokens": proposal.telemetry.input_tokens if proposal.telemetry else 0,
                        "output_tokens": proposal.telemetry.output_tokens if proposal.telemetry else 0,
                        "cache_read_tokens": proposal.telemetry.cache_read_tokens if proposal.telemetry else 0,
                        "cache_write_tokens": proposal.telemetry.cache_write_tokens if proposal.telemetry else 0,
                        "duration_ms": proposal.telemetry.duration_ms if proposal.telemetry else 0,
                    },
                ),
            )
            await uow.commit()
        if proposal.telemetry is not None:
            self._metrics.llm_call(proposal.telemetry)
        return BriefResult(brief=brief, duplicate=False, telemetry=proposal.telemetry)

    async def get(self, workspace_id: WorkspaceId, engagement_id: EngagementId) -> EngagementBrief:
        async with self._uow_factory() as uow:
            briefs = await uow.briefs.list(workspace_id, engagement_id)
            await uow.commit()
        if not briefs:
            raise AggregateNotFound("brief", engagement_id)
        return max(briefs, key=lambda item: item.updated_at)

    async def annotate(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        text: str,
        *,
        actor: str,
        correlation_id: UUID,
    ) -> EngagementBrief:
        async with self._uow_factory() as uow:
            briefs = await uow.briefs.list(workspace_id, engagement_id)
            if not briefs:
                raise AggregateNotFound("brief", engagement_id)
            current = max(briefs, key=lambda item: item.updated_at)
            brief = current.annotate(actor, text, self._clock.now())
            await uow.briefs.save(workspace_id, brief, current.version)
            await uow.events.append(
                workspace_id,
                EventEnvelope.create(
                    event_type="brief.annotated",
                    schema_version=1,
                    occurred_at=brief.updated_at,
                    workspace_id=workspace_id,
                    engagement_id=engagement_id,
                    aggregate_type="brief",
                    aggregate_id=brief.id,
                    aggregate_version=brief.version,
                    actor=actor,
                    correlation_id=correlation_id,
                    payload={"annotation_count": len(brief.annotations)},
                ),
            )
            await uow.commit()
        return brief

    @staticmethod
    def _validate(context: PlanningContext, proposal: AnalystResult) -> None:
        if not proposal.business_summary.strip():
            raise InvariantViolation("Analyst returned an empty business summary")
        known_assets = {UUID(item.id) for item in context.assets}
        if not set(proposal.high_value_assets).issubset(known_assets):
            raise InvariantViolation("Analyst returned an unknown high-value asset")
        for task in proposal.research_queue:
            if not set(task.asset_ids).issubset(known_assets):
                raise InvariantViolation("Research task references an unknown asset")
        evidence_ids = {item.id for item in context.evidence}
        for abuse_case in proposal.abuse_cases:
            if not set(abuse_case.evidence_ids).issubset(evidence_ids):
                raise InvariantViolation("Abuse case references unknown evidence")
