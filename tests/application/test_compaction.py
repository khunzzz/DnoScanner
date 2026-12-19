from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from dnoscanner.application.compaction import (
    CompactionQualityError,
    CompactionResult,
    ContextCompactor,
    validate_compaction,
)
from dnoscanner.cli import cli
from dnoscanner.ports.agents import PlanningContext
from tests.factories import make_context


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


def test_compaction_benchmark_and_profile_cli(tmp_path: Path) -> None:
    context_path = tmp_path / "context.json"
    report_path = tmp_path / "benchmark.json"
    profile_path = tmp_path / "profile.txt"
    context_path.write_text(make_context().model_dump_json(), encoding="utf-8")

    benchmark = CliRunner().invoke(
        cli,
        ["eval", "benchmark", str(context_path), "--iterations", "5", "--output", str(report_path)],
    )
    profile = CliRunner().invoke(
        cli,
        ["eval", "profile", str(context_path), "--iterations", "2", "--output", str(profile_path)],
    )

    assert benchmark.exit_code == 0, benchmark.output
    report = json.loads(report_path.read_bytes())
    assert report["iterations"] == 5
    assert report["dataset_hash"]
    assert report["p95_duration_us"] >= report["median_duration_us"] >= 0
    assert report["optimization"]["evidence_reference_recall"] == 1
    assert profile.exit_code == 0, profile.output
    assert "compact" in profile_path.read_text(encoding="utf-8")


def test_compaction_quality_gate_rejects_reference_loss() -> None:
    result = ContextCompactor().compact(make_context())
    degraded = CompactionResult(
        context=result.context,
        baseline=result.baseline,
        metrics=result.metrics.model_copy(update={"evidence_reference_recall": 0.5}),
    )

    with pytest.raises(CompactionQualityError, match="evidence"):
        validate_compaction(degraded)
