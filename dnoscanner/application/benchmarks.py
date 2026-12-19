from __future__ import annotations

import statistics
import time
import tracemalloc
from math import ceil

from pydantic import BaseModel, ConfigDict, Field

from dnoscanner.application.compaction import ContextCompactor
from dnoscanner.contracts.context import ContextOptimization
from dnoscanner.domain.common import Fingerprint
from dnoscanner.ports.agents import PlanningContext


class ContextBenchmarkReport(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    scenario: str = "context_compaction"
    dataset_hash: Fingerprint
    iterations: int = Field(ge=1)
    total_duration_ms: float = Field(ge=0)
    median_duration_us: float = Field(ge=0)
    p95_duration_us: float = Field(ge=0)
    variance_duration_us2: float = Field(ge=0)
    memory_peak_bytes: int = Field(ge=0)
    optimization: ContextOptimization


def benchmark_context_compaction(context: PlanningContext, *, iterations: int = 100) -> ContextBenchmarkReport:
    if not 1 <= iterations <= 10_000:
        raise ValueError("Benchmark iterations must be between 1 and 10000")
    dataset_hash = Fingerprint.for_bytes(context.model_dump_json().encode("utf-8"))
    samples: list[int] = []
    tracemalloc.start()
    started = time.perf_counter_ns()
    try:
        for _ in range(iterations):
            operation_started = time.perf_counter_ns()
            result = ContextCompactor().compact(context)
            samples.append(time.perf_counter_ns() - operation_started)
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    duration_ms = (time.perf_counter_ns() - started) / 1_000_000
    durations = sorted(sample / 1000 for sample in samples)
    return ContextBenchmarkReport(
        dataset_hash=dataset_hash,
        iterations=iterations,
        total_duration_ms=duration_ms,
        median_duration_us=statistics.median(durations),
        p95_duration_us=durations[ceil(len(durations) * 0.95) - 1],
        variance_duration_us2=statistics.pvariance(durations),
        memory_peak_bytes=peak,
        optimization=result.metrics,
    )
