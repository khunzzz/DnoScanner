from __future__ import annotations

import asyncio
import contextlib
import json
from uuid import UUID, uuid4

import click

from dnoscanner.cli_support import _container, _emit, _ids, _state, _temporal_client
from dnoscanner.contracts.watch import WatchEvent
from dnoscanner.contracts.workflows import AutonomousControl, AutonomousWorkflowInput, IntentCompletion
from dnoscanner.domain.ids import BudgetId
from dnoscanner.infrastructure.temporal.autonomous import AutonomousWorkflow
from dnoscanner.infrastructure.temporal.verification import VerificationWorkflow
from dnoscanner.infrastructure.temporal.workflows import IntentWorkflow
from dnoscanner.telemetry import redact_text, redact_value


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

    @run.command("logs")
    @click.option("--after", type=click.IntRange(0), default=0)
    @click.option("--interval", type=click.FloatRange(0.1, 60), default=1.0)
    @click.option("--once", is_flag=True, help="Print current events and exit")
    @click.option("--all", "show_all", is_flag=True, help="Include per-artifact evidence events")
    @click.pass_context
    def run_logs(ctx: click.Context, after: int, interval: float, once: bool, show_all: bool) -> None:
        state = _state(ctx)
        workspace_id, engagement_id = _ids(state)
        core = _container(state)

        async def execute() -> None:
            cursor = after
            while True:
                snapshot = await core.watch.poll(workspace_id, engagement_id, after=cursor, limit=100)
                for event in snapshot.events:
                    if event.event_type in {"evidence.captured", "observation.recorded"} and not show_all:
                        continue
                    if state.json_output:
                        payload = redact_value(event.model_dump(mode="json"))
                        click.echo(json.dumps(payload, ensure_ascii=False, sort_keys=True))
                    else:
                        click.echo(_format_watch_event(event))
                cursor = snapshot.cursor
                if once:
                    return
                if not snapshot.events:
                    await asyncio.sleep(interval)

        with contextlib.suppress(KeyboardInterrupt):
            asyncio.run(execute())


def _format_watch_event(event: WatchEvent) -> str:
    return redact_text(_render_watch_event(event))


def _render_watch_event(event: WatchEvent) -> str:
    timestamp = event.occurred_at.strftime("%H:%M:%S")
    details = event.details
    if event.event_type == "planning.started":
        return f"{timestamp} PLAN LLM round started"
    if event.event_type.startswith("planning."):
        lines = [f"{timestamp} PLAN {details.get('completion') or event.event_type.rsplit('.', 1)[-1]}"]
        if details.get("model_id") == "coverage-first-v1":
            lines.append("  Mode: deterministic coverage; no LLM call")
        elif details.get("model_id"):
            lines.append(f"  Model: {details['model_id']}")
        proposed = (
            f"hypotheses={details.get('proposal_hypotheses', 0)} "
            f"actions={details.get('proposal_intents', 0)} findings={details.get('proposal_findings', 0)}"
        )
        lines.append(f"  Proposed: {proposed}")
        lines.append(f"  Accepted: {details.get('accepted_intents', 0)}; duplicates={details.get('duplicates', 0)}")
        if details.get("reason"):
            lines.append(f"  Reason: {details['reason']}")
        if details.get("planner_failure") or details.get("failure_reason"):
            kind = details.get("planner_failure") or "planner_error"
            lines.append(f"  Failure: {kind}: {details.get('failure_reason') or 'no details'}")
        if (
            details.get("duration_ms")
            or details.get("input_tokens")
            or details.get("output_tokens")
            or details.get("model_id")
        ):
            lines.append(
                "  Tokens: "
                f"input={details.get('input_tokens', 0)} output={details.get('output_tokens', 0)} "
                f"cache={details.get('cache_read_tokens', 0)}; duration={details.get('duration_ms', 0)}ms"
            )
        return "\n".join(lines)
    if event.event_type == "brief.started":
        return f"{timestamp} ANALYSIS started"
    if event.event_type == "brief.updated":
        return (
            f"{timestamp} ANALYSIS completed ({details.get('model_id') or 'model'}, {details.get('duration_ms', 0)}ms)\n"
            f"  Result: {details.get('abuse_cases', 0)} abuse cases, {details.get('research_tasks', 0)} research tasks, "
            f"{details.get('unknowns', 0)} unknowns\n"
            f"  Tokens: input={details.get('input_tokens', 0)} output={details.get('output_tokens', 0)}\n"
            "  Read: uv run dnoscanner brief show --plain"
        )
    if event.event_type == "brief.failed":
        return (
            f"{timestamp} ERROR ANALYSIS failed ({details.get('failure_kind') or 'error'})\n"
            f"  Reason: {details.get('reason') or 'unknown error'}\n"
            f"  Model: {details.get('model_id') or '-'}; duration={details.get('duration_ms', 0)}ms"
        )
    if event.event_type == "intent.accepted":
        action = details.get("action_kind") or details.get("capture") or details.get("tool") or "action"
        lines = [f"{timestamp} ACTION {action}"]
        if details.get("target"):
            lines.append(f"  Target: {details['target']}")
        for key in ("replay_mode", "tool_version", "sandbox", "registration"):
            if details.get(key) is not None:
                lines.append(f"  {key}: {details[key]}")
        return "\n".join(lines)
    if event.event_type == "browser.captured":
        return (
            f"{timestamp} DONE browser capture\n"
            f"  HTTP {details.get('status_code', '-')}; requests={details.get('request_count', 0)}; "
            f"console={details.get('console_count', 0)}; page_errors={details.get('page_error_count', 0)}\n"
            f"  Discovered request templates: {details.get('templates', 0)}"
        )
    if event.event_type == "action.approval_requested":
        action = details.get("action_kind", "action")
        lines = [f"{timestamp} WAIT {action} approval required"]
        if details.get("target"):
            lines.append(f"  Target: {details['target']}")
        lines.append("  Inspect: uv run dnoscanner run watch --once")
        return "\n".join(lines)
    if event.event_type == "action.approved":
        return f"{timestamp} START {details.get('action_kind', 'action')} approved"
    if event.event_type == "action.dispatched":
        lines = [f"{timestamp} START {details.get('action_kind', 'action')} dispatched"]
        if details.get("target"):
            lines.append(f"  Target: {details['target']}")
        return "\n".join(lines)
    if event.event_type == "action.approval_expired":
        return f"{timestamp} ERROR {details.get('action_kind', 'action')} approval expired"
    if event.event_type in {"action.failed", "action.unknown_outcome"}:
        action = details.get("action_kind") or "action"
        if event.event_type == "action.unknown_outcome":
            lines = [f"{timestamp} ERROR {action} unknown outcome; reconciliation required"]
        else:
            lines = [f"{timestamp} ERROR {action} failed"]
        if details.get("target"):
            lines.append(f"  Target: {details['target']}")
        lines.append(f"  Reason: {details.get('reason') or 'unspecified'}")
        if event.event_type == "action.unknown_outcome":
            lines.append("  Do not retry blindly; run reconciliation first")
        return "\n".join(lines)
    if event.event_type == "action.operator_denied":
        return f"{timestamp} DONE {details.get('action_kind', 'action')} denied by operator"
    if event.event_type == "action.cancelled":
        action = details.get("action_kind", "action")
        reason = details.get("reason")
        suffix = f"\n  Reason: {reason}" if reason else ""
        return f"{timestamp} DONE {action} cancelled{suffix}"
    if event.event_type == "action.operator_approved":
        return f"{timestamp} START {details.get('action_kind', 'action')} approved by operator"
    if event.event_type == "action.succeeded":
        lines = [f"{timestamp} DONE {details.get('action_kind', 'action')} succeeded"]
        if details.get("target"):
            lines.append(f"  Target: {details['target']}")
        if details.get("requests") is not None:
            lines.append(f"  Requests: {details['requests']}")
        return "\n".join(lines)
    if event.event_type == "intent.completed":
        state = details.get("state", "completed")
        label = "DONE" if state == "completed" else "ERROR"
        lines = [f"{timestamp} {label} intent {state}"]
        if details.get("action_kind"):
            lines.append(f"  Action: {details['action_kind']}")
        if details.get("target"):
            lines.append(f"  Target: {details['target']}")
        if details.get("reason") and details["reason"] != state:
            lines.append(f"  Reason: {details['reason']}")
        return "\n".join(lines)
    if event.event_type == "target_profile.updated":
        return (
            f"{timestamp} PROFILE endpoints={details.get('endpoints', 0)} observations={details.get('observations', 0)}"
        )
    if event.event_type == "traffic.recorded":
        return f"{timestamp} TRAFFIC {event.summary}"
    if event.event_type == "verification.completed":
        return f"{timestamp} VERIFICATION {details.get('state', 'completed')}"
    if event.event_type.startswith("engagement."):
        return f"{timestamp} ENGAGEMENT {details.get('state') or event.summary}"
    values = []
    for key, value in details.items():
        if isinstance(value, list | dict):
            rendered = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        elif value is None:
            continue
        else:
            rendered = str(value)
        values.append(f"{key}={rendered}")
    suffix = f" | {' | '.join(values)}" if values else ""
    return f"{timestamp} {event.event_type}{suffix}"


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
