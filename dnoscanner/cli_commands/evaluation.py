from __future__ import annotations

from pathlib import Path

import click

from dnoscanner.application.benchmarks import benchmark_context_compaction
from dnoscanner.application.compaction import ContextCompactor
from dnoscanner.application.evaluation import compare_agent_modes
from dnoscanner.application.planning import PlanningResult
from dnoscanner.cli_support import _emit
from dnoscanner.ports.agents import PlanningContext
from dnoscanner.ports.freehand import FreehandResult


def register(cli: click.Group) -> None:
    @cli.group("eval")
    def evaluation() -> None:
        pass

    @evaluation.command("compare")
    @click.option("--freehand", "freehand_path", type=click.Path(exists=True, path_type=Path), required=True)
    @click.option("--planning", "planning_path", type=click.Path(exists=True, path_type=Path), required=True)
    @click.pass_context
    def evaluation_compare(ctx: click.Context, freehand_path: Path, planning_path: Path) -> None:
        report = compare_agent_modes(
            FreehandResult.model_validate_json(freehand_path.read_bytes()),
            PlanningResult.model_validate_json(planning_path.read_bytes()),
        )
        _emit(ctx, report)

    @evaluation.command("compact")
    @click.argument("context_path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
    @click.option("--output", type=click.Path(dir_okay=False, path_type=Path))
    @click.pass_context
    def evaluation_compact(ctx: click.Context, context_path: Path, output: Path | None) -> None:
        context = PlanningContext.model_validate_json(context_path.read_bytes())
        result = ContextCompactor().compact(context)
        if output is not None:
            output.write_text(result.context.model_dump_json(indent=2) + "\n", encoding="utf-8")
        _emit(ctx, result.metrics)

    @evaluation.command("benchmark")
    @click.argument("context_path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
    @click.option("--iterations", type=click.IntRange(1, 10_000), default=100)
    @click.option("--output", type=click.Path(dir_okay=False, path_type=Path))
    @click.pass_context
    def evaluation_benchmark(ctx: click.Context, context_path: Path, iterations: int, output: Path | None) -> None:
        context = PlanningContext.model_validate_json(context_path.read_bytes())
        report = benchmark_context_compaction(context, iterations=iterations)
        if output is not None:
            output.write_text(report.model_dump_json(indent=2) + "\n", encoding="utf-8")
        _emit(ctx, report)

    @evaluation.command("profile")
    @click.argument("context_path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
    @click.option("--iterations", type=click.IntRange(1, 10_000), default=100)
    @click.option("--output", type=click.Path(dir_okay=False, path_type=Path), required=True)
    @click.pass_context
    def evaluation_profile(ctx: click.Context, context_path: Path, iterations: int, output: Path) -> None:
        try:
            from pyinstrument import Profiler
        except ImportError as exc:
            raise RuntimeError("Profiling requires the dev dependency pyinstrument") from exc
        context = PlanningContext.model_validate_json(context_path.read_bytes())
        profiler = Profiler(interval=0.00001)
        profiler.start()
        for _ in range(iterations):
            ContextCompactor().compact(context)
        profiler.stop()
        output.write_text(profiler.output_text(), encoding="utf-8")
        _emit(ctx, {"output": output, "iterations": iterations})
