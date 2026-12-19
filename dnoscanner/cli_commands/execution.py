from __future__ import annotations

import asyncio
from uuid import UUID, uuid4

import click

from dnoscanner.cli_support import _container, _emit, _ids, _state, _temporal_client
from dnoscanner.contracts.workflows import AutonomousControl, AutonomousWorkflowInput, IntentCompletion
from dnoscanner.domain.ids import BudgetId
from dnoscanner.infrastructure.temporal.autonomous import AutonomousWorkflow
from dnoscanner.infrastructure.temporal.verification import VerificationWorkflow
from dnoscanner.infrastructure.temporal.workflows import IntentWorkflow


def register(cli: click.Group) -> None:
    @cli.group()
    def run() -> None:
        pass

    @run.command("once")
    @click.option("--budget", "budget_id", type=click.UUID)
    @click.pass_context
    def run_once(ctx: click.Context, budget_id: UUID | None) -> None:
        state = _state(ctx)
        workspace_id, engagement_id = _ids(state)
        core = _container(state)
        input = AutonomousWorkflowInput(
            workspace_id=workspace_id,
            engagement_id=engagement_id,
            budget_id=BudgetId(budget_id) if budget_id is not None else None,
        )

        async def execute() -> dict[str, object]:
            result = await core.autonomous.round(input, actor="operator", correlation_id=uuid4())
            client = await _temporal_client(state)
            outcomes = []
            verifications = []
            completions = []
            for submission in result.submissions:
                handle = await client.start_workflow(
                    IntentWorkflow.run,
                    submission,
                    id=f"intent-{submission.action.id}",
                    task_queue=state.settings.temporal.task_queue,
                )
                outcome = await handle.result()
                outcomes.append(outcome.model_dump(mode="json"))
                completions.append(IntentCompletion(intent_id=submission.action.intent_id, state=outcome.state))
            await core.autonomous.complete_intents(
                input,
                tuple(completions),
                actor="operator",
                correlation_id=uuid4(),
            )
            for verification_input in result.verifications:
                verification_handle = await client.start_workflow(
                    VerificationWorkflow.run,
                    verification_input,
                    id=f"verification-{verification_input.run_id}",
                    task_queue=state.settings.temporal.task_queue,
                )
                verification_result = await verification_handle.result()
                verifications.append(verification_result.model_dump(mode="json"))
            return {"round": result, "outcomes": outcomes, "verifications": verifications}

        _emit(ctx, asyncio.run(execute()))

    @run.command("auto")
    @click.option("--budget", "budget_id", type=click.UUID)
    @click.option("--interval", type=click.IntRange(1, 3600), default=5)
    @click.option("--max-rounds", type=click.IntRange(1, 10_000), default=100)
    @click.pass_context
    def run_auto(ctx: click.Context, budget_id: UUID | None, interval: int, max_rounds: int) -> None:
        state = _state(ctx)
        workspace_id, engagement_id = _ids(state)
        input = AutonomousWorkflowInput(
            workspace_id=workspace_id,
            engagement_id=engagement_id,
            budget_id=BudgetId(budget_id) if budget_id is not None else None,
            round_interval_seconds=interval,
            max_rounds=max_rounds,
        )

        async def execute() -> dict[str, str]:
            client = await _temporal_client(state)
            workflow_id = f"autonomous-{engagement_id}"
            await client.start_workflow(
                AutonomousWorkflow.run,
                input,
                id=workflow_id,
                task_queue=state.settings.temporal.task_queue,
            )
            return {"workflow_id": workflow_id}

        _emit(ctx, asyncio.run(execute()))

    @run.command("pause")
    @click.pass_context
    def run_pause(ctx: click.Context) -> None:
        asyncio.run(_run_control(ctx, AutonomousControl.PAUSE))

    @run.command("resume")
    @click.pass_context
    def run_resume(ctx: click.Context) -> None:
        asyncio.run(_run_control(ctx, AutonomousControl.RESUME))

    @run.command("abort")
    @click.pass_context
    def run_abort(ctx: click.Context) -> None:
        asyncio.run(_run_control(ctx, AutonomousControl.ABORT))

    @run.command("watch")
    @click.option("--after", type=click.IntRange(0), default=0)
    @click.option("--interval", type=click.FloatRange(0.1, 60), default=1.0)
    @click.option("--once", is_flag=True, help="Emit one snapshot without starting the TUI")
    @click.pass_context
    def run_watch(ctx: click.Context, after: int, interval: float, once: bool) -> None:
        state = _state(ctx)
        workspace_id, engagement_id = _ids(state)
        core = _container(state)
        if once:
            snapshot = asyncio.run(core.watch.poll(workspace_id, engagement_id, after=after))
            _emit(ctx, snapshot)
            return

        async def execute() -> None:
            from dnoscanner.infrastructure.temporal.control import TemporalWatchControl
            from dnoscanner.infrastructure.textual.watch import WatchApp

            client = await _temporal_client(state)
            app = WatchApp(
                core.watch,
                workspace_id,
                engagement_id,
                control=TemporalWatchControl(client, engagement_id),
                interval=interval,
                after=after,
            )
            await app.run_async()

        asyncio.run(execute())


async def _run_control(ctx: click.Context, operation: AutonomousControl) -> None:
    state = _state(ctx)
    _, engagement_id = _ids(state)
    client = await _temporal_client(state)
    handle = client.get_workflow_handle(f"autonomous-{engagement_id}")
    match operation:
        case AutonomousControl.PAUSE:
            result = await handle.execute_update(AutonomousWorkflow.pause)
        case AutonomousControl.RESUME:
            result = await handle.execute_update(AutonomousWorkflow.resume)
        case AutonomousControl.ABORT:
            result = await handle.execute_update(AutonomousWorkflow.abort)
        case _:
            raise ValueError(f"Unsupported autonomous control: {operation}")
    _emit(ctx, result)
