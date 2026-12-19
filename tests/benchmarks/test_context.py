from __future__ import annotations

import pytest

from dnoscanner.application.compaction import ContextCompactor
from tests.factories import make_context

pytestmark = pytest.mark.benchmark


def test_context_compaction_benchmark(benchmark) -> None:
    context = make_context()

    result = benchmark(ContextCompactor().compact, context)

    assert result.metrics.token_savings > 0
    assert result.metrics.observation_reference_recall == 1
    assert result.metrics.evidence_reference_recall == 1
    assert result.metrics.artifact_content_recall == 1
