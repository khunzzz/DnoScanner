from __future__ import annotations

import json
import time
from dataclasses import asdict

from pydantic import BaseModel, ConfigDict

from dnoscanner.application.action_catalog import ActionCatalog
from dnoscanner.application.compaction import ContextCompactor
from dnoscanner.application.unit_of_work import UnitOfWork
from dnoscanner.contracts.context import (
    ActionCapability,
    ArtifactSlice,
    AssetReference,
    ContextOptimization,
    ContextSection,
    EvidenceReference,
    ObservationView,
    RequestTemplateReference,
)
from dnoscanner.domain.brief import ResearchTask
from dnoscanner.domain.budget import BudgetAccount
from dnoscanner.domain.common import Fingerprint, canonical_json, deterministic_id
from dnoscanner.domain.coverage import CoverageRecord
from dnoscanner.domain.engagement import Engagement
from dnoscanner.domain.errors import InvariantViolation
from dnoscanner.domain.evidence import Evidence
from dnoscanner.domain.execution import Intent, Observation
from dnoscanner.domain.graphs import DomainGraph
from dnoscanner.domain.hypothesis import Hypothesis, NegativeResult
from dnoscanner.domain.ids import AssetId, EvidenceId, TargetProfileId
from dnoscanner.domain.planning import PlanningState
from dnoscanner.domain.target import TargetProfile
from dnoscanner.ports.agents import PlanningContext
from dnoscanner.ports.artifacts import ArtifactStore, RangedArtifactStore


class CompiledContext(BaseModel):
    model_config = ConfigDict(frozen=True)

    context: PlanningContext
    evidence_hash: Fingerprint
    state_hash: Fingerprint
    optimization: ContextOptimization


class ContextCompiler:
    def __init__(
        self,
        artifacts: ArtifactStore | None,
        *,
        max_slices: int = 12,
        slice_bytes: int = 2000,
        action_kinds: tuple[str, ...] = (),
    ) -> None:
        self._artifacts = artifacts
        self._max_slices = max_slices
        self._slice_bytes = slice_bytes
        self._action_catalog = ActionCatalog(action_kinds)
        self._compactor = ContextCompactor()

    async def compile(
        self,
        uow: UnitOfWork,
        engagement: Engagement,
        state: PlanningState,
        *,
        coverage: tuple[CoverageRecord, ...],
        hypotheses: tuple[Hypothesis, ...],
        intents: tuple[Intent, ...],
        graphs: tuple[DomainGraph, ...],
        budget: BudgetAccount | None,
        negative_history: tuple[NegativeResult, ...],
        pivot_reasons: tuple[str, ...],
        token_budget: int = 20_000,
        include_brief: bool = True,
        signal_state: dict[str, object] | None = None,
    ) -> CompiledContext:
        recent_observations: tuple[Observation, ...] = tuple(
            sorted(
                await uow.observations.list(engagement.workspace_id, engagement.id),
                key=lambda item: item.observed_at,
                reverse=True,
            )[:20]
        )
        observations = tuple(
            ObservationView(
                id=item.id,
                source=item.source,
                summary=item.summary,
                observed_at=item.observed_at,
                evidence_ids=item.evidence_ids,
            )
            for item in recent_observations
        )
        profile_id = TargetProfileId(deterministic_id("dnoscanner.target-profile.v1", str(engagement.id)))
        target_profile = await uow.target_profiles.get(engagement.workspace_id, profile_id)
        locks = await uow.tool_locks.list(engagement.workspace_id, engagement.workspace_id)
        tool_lock = max(locks, key=lambda item: item.version) if locks else None
        templates = await uow.request_templates.list(engagement.workspace_id, engagement.id)
        template_references = self._action_catalog.templates(templates)
        actions = self._action_catalog.describe(templates, tool_lock)
        evidence = await uow.evidence.list(engagement.workspace_id, engagement.id)
        evidence_by_id = {item.id: item for item in evidence}
        redactions = {item.redaction_of: item for item in evidence if item.redaction_of is not None}
        linked_ids = (
            {evidence_id for item in observations for evidence_id in item.evidence_ids}
            | {evidence_id for record in coverage for evidence_id in record.evidence_ids}
            | {evidence_id for proof in state.goal_proofs for evidence_id in proof.evidence_ids}
        )
        ordered_evidence = sorted(
            evidence,
            key=lambda item: (item.id not in linked_ids, -item.captured_at.timestamp()),
        )
        references = tuple(self._reference(item) for item in ordered_evidence[:50])
        evidence_hash = Fingerprint.create(
            "planning.evidence.v2",
            canonical_json(
                {
                    "graphs": [asdict(graph) for graph in graphs],
                    "coverage": [asdict(record) for record in coverage],
                    "goal_proofs": [asdict(proof) for proof in state.goal_proofs],
                    "observations": [item.model_dump(mode="json") for item in observations],
                    "evidence": [item.model_dump(mode="json") for item in references],
                }
            ),
        )
        briefs = await uow.briefs.list(engagement.workspace_id, engagement.id)
        latest_brief = max(briefs, key=lambda item: item.updated_at) if briefs else None
        research_queue = latest_brief.research_queue if latest_brief is not None else ()
        state_hash = Fingerprint.create(
            "planning.state.v3",
            canonical_json(
                {
                    "engagement": {
                        "id": str(engagement.id),
                        "version": engagement.version,
                        "state": engagement.state.value,
                        "goals": [asdict(goal) for goal in engagement.goals],
                    },
                    "evidence_hash": evidence_hash.value,
                    "hypotheses": [asdict(hypothesis) for hypothesis in hypotheses],
                    "intents": [asdict(intent) for intent in intents],
                    "budget": asdict(budget) if budget is not None else None,
                    "brief": asdict(latest_brief) if include_brief and latest_brief is not None else None,
                    "actions": [item.model_dump(mode="json") for item in actions],
                    "request_templates": [item.model_dump(mode="json") for item in template_references],
                    "target_profile": asdict(target_profile) if target_profile is not None else None,
                    "negative_history": [asdict(item) for item in negative_history],
                    "pivot_reasons": list(pivot_reasons),
                    "signals": signal_state,
                    "compiler_version": "context-v3",
                    "prompt_version": "planner-v1",
                    "token_budget": token_budget,
                }
            ),
        )
        slices = await self._slices(uow, evidence_by_id, redactions, references)
        assets_by_origin = {
            json.loads(dict(node.attributes)["origin"]): AssetReference(
                id=str(node.asset_id),
                origin=json.loads(dict(node.attributes)["origin"]),
            )
            for graph in graphs
            for node in graph.nodes
            if node.kind == "asset" and node.asset_id is not None and "origin" in dict(node.attributes)
        }
        for origin in engagement.scope.origins:
            if origin.key not in assets_by_origin:
                asset_id = AssetId(deterministic_id("dnoscanner.asset.v1", (str(engagement.id), origin.key)))
                assets_by_origin[origin.key] = AssetReference(id=str(asset_id), origin=origin.key)
        assets = tuple(assets_by_origin.values())
        constraints = tuple(f"{goal.statement}: {goal.success_criteria}" for goal in engagement.goals)
        baseline_sections = self._sections(
            engagement,
            coverage,
            hypotheses,
            intents,
            negative_history,
            pivot_reasons,
            constraints,
            assets,
            actions,
            template_references,
            target_profile,
            research_queue,
            references,
            observations,
            slices,
        )
        started = time.perf_counter_ns()
        compacted_observations = self._compactor.compact_observations(observations)
        compacted_slices = self._compactor.compact_slices(slices)
        duration_ns = time.perf_counter_ns() - started
        context = self._build_context(
            engagement,
            state_hash,
            coverage,
            hypotheses,
            intents,
            negative_history,
            pivot_reasons,
            constraints,
            assets,
            actions,
            template_references,
            target_profile,
            research_queue,
            references,
            compacted_observations,
            compacted_slices,
            token_budget,
        )
        optimization = self._compactor.measure(
            context,
            baseline_sections=baseline_sections,
            baseline_observations=observations,
            baseline_slices=slices,
            duration_ns=duration_ns,
        )
        return CompiledContext(
            context=context,
            evidence_hash=evidence_hash,
            state_hash=state_hash,
            optimization=optimization,
        )

    async def _slices(
        self,
        uow: UnitOfWork,
        evidence_by_id: dict[EvidenceId, Evidence],
        redactions: dict[EvidenceId, Evidence],
        references: tuple[EvidenceReference, ...],
    ) -> tuple[ArtifactSlice, ...]:
        slices = []
        for reference in references[: self._max_slices]:
            source = evidence_by_id[reference.id]
            evidence = redactions.get(source.id, source)
            if "sensitive" in evidence.artifact.acl and evidence.redaction_of is None:
                continue
            if not self._is_text(evidence.artifact.media_type):
                continue
            if self._artifacts is None:
                raise InvariantViolation("Artifact store is required for evidence slices")
            if isinstance(self._artifacts, RangedArtifactStore):
                payload = await self._artifacts.read_range(evidence.artifact, offset=0, limit=self._slice_bytes + 1)
            else:
                payload = await self._artifacts.get(evidence.artifact)
            text = payload[: self._slice_bytes].decode("utf-8", errors="ignore")
            slices.append(
                ArtifactSlice(
                    evidence_id=evidence.id,
                    artifact_id=evidence.artifact.id,
                    sha256=evidence.artifact.sha256,
                    media_type=evidence.artifact.media_type,
                    text=text,
                    truncated=len(payload) > self._slice_bytes,
                )
            )
        return tuple(slices)

    def _build_context(
        self,
        engagement: Engagement,
        state_hash: Fingerprint,
        coverage: tuple[CoverageRecord, ...],
        hypotheses: tuple[Hypothesis, ...],
        intents: tuple[Intent, ...],
        negative_history: tuple[NegativeResult, ...],
        pivot_reasons: tuple[str, ...],
        constraints: tuple[str, ...],
        assets: tuple[AssetReference, ...],
        actions: tuple[ActionCapability, ...],
        templates: tuple[RequestTemplateReference, ...],
        target_profile: TargetProfile | None,
        research_queue: tuple[ResearchTask, ...],
        references: tuple[EvidenceReference, ...],
        observations: tuple[ObservationView, ...],
        slices: tuple[ArtifactSlice, ...],
        token_budget: int,
    ) -> PlanningContext:
        while True:
            sections = self._sections(
                engagement,
                coverage,
                hypotheses,
                intents,
                negative_history,
                pivot_reasons,
                constraints,
                assets,
                actions,
                templates,
                target_profile,
                research_queue,
                references,
                observations,
                slices,
            )
            prompt = "\n\n".join(f"## {section.name}\n{section.content_json}" for section in sections)
            estimate = len(prompt.encode("utf-8")) // 4 + 1
            if estimate <= token_budget:
                context_hash = Fingerprint.create("dnoscanner.context.v1", prompt)
                return PlanningContext(
                    engagement_id=engagement.id,
                    state_hash=state_hash,
                    goals=engagement.goals,
                    coverage=coverage,
                    hypotheses=hypotheses,
                    active_intents=intents,
                    negative_history=negative_history,
                    pivot_reasons=pivot_reasons,
                    strategy="alternative" if pivot_reasons else "default",
                    token_budget=token_budget,
                    operator_constraints=constraints,
                    assets=assets,
                    actions=actions,
                    request_templates=templates,
                    target_profile=target_profile,
                    research_queue=research_queue,
                    evidence=references,
                    observations=observations,
                    artifact_slices=slices,
                    sections=sections,
                    context_hash=context_hash,
                    token_estimate=estimate,
                )
            if not slices:
                raise InvariantViolation("Mandatory planning context exceeds token budget")
            slices = slices[:-1]

    @staticmethod
    def _sections(
        engagement: Engagement,
        coverage: tuple[CoverageRecord, ...],
        hypotheses: tuple[Hypothesis, ...],
        intents: tuple[Intent, ...],
        negative_history: tuple[NegativeResult, ...],
        pivot_reasons: tuple[str, ...],
        constraints: tuple[str, ...],
        assets: tuple[AssetReference, ...],
        actions: tuple[ActionCapability, ...],
        templates: tuple[RequestTemplateReference, ...],
        target_profile: TargetProfile | None,
        research_queue: tuple[ResearchTask, ...],
        references: tuple[EvidenceReference, ...],
        observations: tuple[ObservationView, ...],
        slices: tuple[ArtifactSlice, ...],
    ) -> tuple[ContextSection, ...]:
        values = (
            ("operator_goals", constraints),
            ("assets", [item.model_dump(mode="json") for item in assets]),
            ("actions", [item.model_dump(mode="json") for item in actions]),
            ("request_templates", [item.model_dump(mode="json") for item in templates]),
            ("target_profile", asdict(target_profile) if target_profile is not None else None),
            ("research_queue", [asdict(item) for item in research_queue]),
            ("coverage", [asdict(item) for item in coverage]),
            ("hypotheses", [asdict(item) for item in hypotheses]),
            ("active_intents", [asdict(item) for item in intents]),
            ("negative_history", [asdict(item) for item in negative_history]),
            ("pivot_reasons", pivot_reasons),
            ("evidence", [item.model_dump(mode="json") for item in references]),
            ("observations", [item.model_dump(mode="json", exclude_defaults=True) for item in observations]),
            ("artifact_slices", [item.model_dump(mode="json") for item in slices]),
        )
        return tuple(ContextSection(name=name, content_json=canonical_json(value)) for name, value in values)

    @staticmethod
    def _reference(evidence: Evidence) -> EvidenceReference:
        return EvidenceReference(
            id=evidence.id,
            artifact_id=evidence.artifact.id,
            role=evidence.role,
            source=evidence.source,
            sha256=evidence.artifact.sha256,
            size=evidence.artifact.size,
            captured_at=evidence.captured_at,
            target_build=evidence.target_build,
            session_version=evidence.session_version,
            redaction_of=evidence.redaction_of,
        )

    @staticmethod
    def _is_text(media_type: str) -> bool:
        return media_type.startswith("text/") or media_type in {
            "application/json",
            "application/javascript",
            "application/http-request",
            "application/http-response",
        }
