from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

from click.testing import CliRunner

from dnoscanner.application.compaction import ContextCompactor
from dnoscanner.cli import cli
from dnoscanner.contracts.context import (
    ArtifactSlice,
    ContextSection,
    EvidenceReference,
    ObservationView,
)
from dnoscanner.domain.common import Fingerprint, canonical_json
from dnoscanner.domain.evidence import EvidenceRole
from dnoscanner.domain.ids import ArtifactId, EvidenceId, ObservationId, new_id
from dnoscanner.ports.agents import PlanningContext


def make_context() -> PlanningContext:
    now = datetime.now(UTC)
    summary = "Repeated response structure " + "x" * 300
    evidence_1 = EvidenceId(new_id())
    evidence_2 = EvidenceId(new_id())
    observations = (
        ObservationView(
            id=ObservationId(new_id()),
            source="http.replay",
            summary=summary,
            observed_at=now,
            evidence_ids=(evidence_1,),
        ),
        ObservationView(
            id=ObservationId(new_id()),
            source="http.replay",
            summary=summary,
            observed_at=now,
            evidence_ids=(evidence_2,),
        ),
        ObservationView(
            id=ObservationId(new_id()),
            source="operator.note",
            summary="Different fact",
            observed_at=now,
            evidence_ids=(),
        ),
    )
    digest = Fingerprint.for_bytes(b"same response")
    slices = tuple(
        ArtifactSlice(
            evidence_id=evidence_id,
            artifact_id=ArtifactId(new_id()),
            sha256=digest,
            media_type="text/plain",
            text="same response " + "y" * 300,
            truncated=False,
        )
        for evidence_id in (evidence_1, evidence_2)
    )
    references = tuple(
        EvidenceReference(
            id=evidence_id,
            artifact_id=artifact_id,
            role=EvidenceRole.CONTEXT,
            source="test",
            sha256=digest,
            size=100,
            captured_at=now,
            target_build="build-1",
            session_version="1",
        )
        for evidence_id, artifact_id in ((evidence_1, ArtifactId(new_id())), (evidence_2, ArtifactId(new_id())))
    )
    sections = (
        ContextSection(name="operator_goals", content_json=canonical_json(["Preserve this goal"])),
        ContextSection(
            name="observations",
            content_json=canonical_json([item.model_dump(mode="json", exclude_defaults=True) for item in observations]),
        ),
        ContextSection(
            name="artifact_slices",
            content_json=canonical_json([item.model_dump(mode="json") for item in slices]),
        ),
    )
    return PlanningContext(
        engagement_id=new_id(),
        state_hash=Fingerprint.create("test", "state"),
        goals=(),
        coverage=(),
        hypotheses=(),
        active_intents=(),
        evidence=references,
        observations=observations,
        artifact_slices=slices,
        sections=sections,
    )


def test_context_compaction_preserves_references_and_is_idempotent() -> None:
    context = make_context()
    compactor = ContextCompactor()

    result = compactor.compact(context)
    repeated = compactor.compact(result.context)

    assert result.metrics.optimized_tokens < result.metrics.baseline_tokens
    assert result.metrics.token_savings > 0
    assert result.metrics.observations_before == 3
    assert result.metrics.observations_after == 2
    assert result.metrics.artifact_slices_before == 2
    assert result.metrics.artifact_slices_after == 1
    assert result.metrics.observation_reference_recall == 1
    assert result.metrics.evidence_reference_recall == 1
    assert result.metrics.artifact_content_recall == 1
    assert result.context.observations[0].occurrences == 2
    assert len(result.context.observations[0].source_observation_ids) == 2
    assert len(result.context.observations[0].evidence_ids) == 2
    assert result.context.sections[0] == context.sections[0]
    assert repeated.context.context_hash == result.context.context_hash
    assert repeated.metrics.token_savings == 0


def test_compaction_cli_writes_optimized_context_and_report(tmp_path: Path) -> None:
    context_path = tmp_path / "context.json"
    output_path = tmp_path / "compact.json"
    context_path.write_text(make_context().model_dump_json(), encoding="utf-8")

    result = CliRunner().invoke(cli, ["eval", "compact", str(context_path), "--output", str(output_path)])

    assert result.exit_code == 0, result.output
    report = json.loads(result.output)
    assert report["token_savings"] > 0
    assert report["evidence_reference_recall"] == 1
    optimized = PlanningContext.model_validate_json(output_path.read_bytes())
    assert len(optimized.observations) == 2
    assert len(optimized.artifact_slices) == 1
