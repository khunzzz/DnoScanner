from __future__ import annotations

import time

from pydantic import BaseModel, ConfigDict

from dnoscanner.contracts.context import (
    ArtifactSlice,
    ContextOptimization,
    ContextSection,
    EvidenceReference,
    ObservationView,
)
from dnoscanner.domain.common import Fingerprint, canonical_json
from dnoscanner.domain.errors import InvariantViolation
from dnoscanner.domain.ids import EvidenceId, ObservationId
from dnoscanner.ports.agents import PlanningContext


class CompactionResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    context: PlanningContext
    metrics: ContextOptimization
    baseline: PlanningContext


class CompactionQualityError(InvariantViolation):
    pass


class ContextCompactor:
    def compact(self, context: PlanningContext) -> CompactionResult:
        started = time.perf_counter_ns()
        observations = self.compact_observations(context.observations)
        slices = self.compact_slices(context.artifact_slices)
        sections = self._replace_sections(context.sections, observations, slices)
        compacted = self._finalize(context, observations, slices, sections)
        metrics = self.measure(
            compacted,
            baseline_sections=context.sections,
            baseline_observations=context.observations,
            baseline_slices=context.artifact_slices,
            duration_ns=time.perf_counter_ns() - started,
        )
        result = CompactionResult(context=compacted, metrics=metrics, baseline=context)
        validate_compaction(result)
        return result

    @staticmethod
    def compact_observations(observations: tuple[ObservationView, ...]) -> tuple[ObservationView, ...]:
        grouped: dict[tuple[str, str], ObservationView] = {}
        for item in observations:
            key = item.source, item.summary
            existing = grouped.get(key)
            if existing is None:
                grouped[key] = item
                continue
            grouped[key] = ObservationView(
                id=existing.id,
                source=existing.source,
                summary=existing.summary,
                observed_at=max(existing.observed_at, item.observed_at),
                evidence_ids=_unique((*existing.evidence_ids, *item.evidence_ids)),
                occurrences=existing.occurrences + item.occurrences,
                source_observation_ids=_unique(
                    (
                        *(existing.source_observation_ids or (existing.id,)),
                        *(item.source_observation_ids or (item.id,)),
                    )
                ),
            )
        return tuple(grouped.values())

    @staticmethod
    def compact_slices(slices: tuple[ArtifactSlice, ...]) -> tuple[ArtifactSlice, ...]:
        unique: dict[Fingerprint, ArtifactSlice] = {}
        for item in slices:
            unique.setdefault(item.sha256, item)
        return tuple(unique.values())

    def measure(
        self,
        context: PlanningContext,
        *,
        baseline_sections: tuple[ContextSection, ...],
        baseline_observations: tuple[ObservationView, ...],
        baseline_slices: tuple[ArtifactSlice, ...],
        duration_ns: int,
    ) -> ContextOptimization:
        baseline_bytes = len(_prompt(baseline_sections).encode("utf-8"))
        optimized_bytes = len(context.render_prompt().encode("utf-8"))
        baseline_observation_ids = _observation_ids(baseline_observations)
        optimized_observation_ids = _observation_ids(context.observations)
        baseline_evidence_ids = _evidence_ids(baseline_observations, context.evidence)
        optimized_evidence_ids = _evidence_ids(context.observations, context.evidence)
        baseline_artifacts = {item.sha256 for item in baseline_slices}
        optimized_artifacts = {item.sha256 for item in context.artifact_slices}
        return ContextOptimization(
            baseline_tokens=baseline_bytes // 4 + 1,
            optimized_tokens=context.token_estimate,
            token_savings=baseline_bytes // 4 + 1 - context.token_estimate,
            baseline_bytes=baseline_bytes,
            optimized_bytes=optimized_bytes,
            observations_before=sum(item.occurrences for item in baseline_observations),
            observations_after=len(context.observations),
            artifact_slices_before=len(baseline_slices),
            artifact_slices_after=len(context.artifact_slices),
            observation_reference_recall=_recall(baseline_observation_ids, optimized_observation_ids),
            evidence_reference_recall=_recall(baseline_evidence_ids, optimized_evidence_ids),
            artifact_content_recall=_recall(baseline_artifacts, optimized_artifacts),
            duration_us=duration_ns // 1000,
        )

    @staticmethod
    def _replace_sections(
        sections: tuple[ContextSection, ...],
        observations: tuple[ObservationView, ...],
        slices: tuple[ArtifactSlice, ...],
    ) -> tuple[ContextSection, ...]:
        replacements = {
            "observations": canonical_json(
                [item.model_dump(mode="json", exclude_defaults=True) for item in observations]
            ),
            "artifact_slices": canonical_json([item.model_dump(mode="json") for item in slices]),
        }
        return tuple(
            ContextSection(name=item.name, content_json=replacements.get(item.name, item.content_json))
            for item in sections
        )

    @staticmethod
    def _finalize(
        context: PlanningContext,
        observations: tuple[ObservationView, ...],
        slices: tuple[ArtifactSlice, ...],
        sections: tuple[ContextSection, ...],
    ) -> PlanningContext:
        prompt = _prompt(sections)
        return context.model_copy(
            update={
                "observations": observations,
                "artifact_slices": slices,
                "sections": sections,
                "context_hash": Fingerprint.create("dnoscanner.context.v1", prompt),
                "token_estimate": len(prompt.encode("utf-8")) // 4 + 1,
            }
        )


def validate_compaction(result: CompactionResult) -> None:
    metrics = result.metrics
    if any(
        value != 1.0
        for value in (
            metrics.observation_reference_recall,
            metrics.evidence_reference_recall,
            metrics.artifact_content_recall,
        )
    ):
        raise CompactionQualityError("Compaction lost observation, evidence, or artifact references")
    before = {item.name: item.content_json for item in result.baseline.sections}
    after = {item.name: item.content_json for item in result.context.sections}
    for name, content in before.items():
        if name not in {"observations", "artifact_slices"} and after.get(name) != content:
            raise CompactionQualityError(f"Compaction changed mandatory section: {name}")


def _prompt(sections: tuple[ContextSection, ...]) -> str:
    return "\n\n".join(f"## {section.name}\n{section.content_json}" for section in sections)


def _unique[T](values: tuple[T, ...]) -> tuple[T, ...]:
    return tuple(dict.fromkeys(values))


def _observation_ids(observations: tuple[ObservationView, ...]) -> set[ObservationId]:
    return {observation_id for item in observations for observation_id in (item.source_observation_ids or (item.id,))}


def _evidence_ids(
    observations: tuple[ObservationView, ...],
    references: tuple[EvidenceReference, ...],
) -> set[EvidenceId]:
    ids = {evidence_id for observation in observations for evidence_id in observation.evidence_ids}
    ids.update(item.id for item in references)
    return ids


def _recall[T](before: set[T], after: set[T]) -> float:
    return len(before & after) / len(before) if before else 1.0
