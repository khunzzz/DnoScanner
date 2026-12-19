from __future__ import annotations

import asyncio
from pathlib import Path
from uuid import UUID, uuid4

import click

from dnoscanner.cli_support import _container, _emit, _ids, _state, _temporal_client
from dnoscanner.domain.evidence import EvidenceRole
from dnoscanner.domain.ids import (
    BudgetId,
)
from dnoscanner.infrastructure.temporal.workflows import IntentWorkflow


def register(cli: click.Group) -> None:
    @cli.group()
    def browser() -> None:
        pass

    @browser.command("capture")
    @click.argument("url")
    @click.option("--budget", "budget_id", type=UUID, required=True)
    @click.option("--role", required=True)
    @click.option("--full-page/--no-full-page", default=True)
    @click.option("--trace", is_flag=True)
    @click.option("--timeout", "timeout_seconds", type=click.FloatRange(1, 120), default=30)
    @click.option("--max-requests", type=click.IntRange(1, 1000), default=50)
    @click.option(
        "--evidence-role", type=click.Choice([item.value for item in EvidenceRole]), default=EvidenceRole.CONTEXT.value
    )
    @click.option("--idempotency-key")
    @click.option("--wait", is_flag=True)
    @click.pass_context
    def browser_capture(
        ctx: click.Context,
        url: str,
        budget_id: UUID,
        role: str,
        full_page: bool,
        trace: bool,
        timeout_seconds: float,
        max_requests: int,
        evidence_role: str,
        idempotency_key: str | None,
        wait: bool,
    ) -> None:
        state = _state(ctx)
        workspace_id, engagement_id = _ids(state)
        core = _container(state)
        browser_service = core.browser
        if browser_service is None:
            raise RuntimeError("Browser service is unavailable")

        async def run() -> dict[str, object]:
            submission = await browser_service.capture(
                workspace_id,
                engagement_id,
                BudgetId(budget_id),
                url,
                role=role,
                full_page=full_page,
                trace=trace,
                timeout_seconds=timeout_seconds,
                max_requests=max_requests,
                evidence_role=EvidenceRole(evidence_role),
                idempotency_key=idempotency_key,
            )
            client = await _temporal_client(state)
            handle = await client.start_workflow(
                IntentWorkflow.run,
                submission.input,
                id=submission.workflow_id,
                task_queue=state.settings.temporal.task_queue,
            )
            output: dict[str, object] = {
                "workflow_id": submission.workflow_id,
                "action_id": str(submission.input.action.id),
                "duplicate": submission.duplicate,
            }
            if wait:
                result = await handle.result()
                output["result"] = result.model_dump(mode="json")
            return output

        result = asyncio.run(run())
        _emit(ctx, result, summary=f"{result['workflow_id']} action={result['action_id']}")

    @cli.group()
    def web() -> None:
        pass

    @web.command("analyze-js")
    @click.argument("path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
    @click.option("--url", "source_url", required=True)
    @click.option("--role", required=True)
    @click.option("--source-map", type=click.Path(exists=True, dir_okay=False, path_type=Path))
    @click.pass_context
    def web_analyze_js(
        ctx: click.Context,
        path: Path,
        source_url: str,
        role: str,
        source_map: Path | None,
    ) -> None:
        state = _state(ctx)
        workspace_id, engagement_id = _ids(state)
        core = _container(state)
        web_surface = core.web_surface
        if web_surface is None:
            raise RuntimeError("Web surface service is unavailable")
        with path.open("rb") as stream:
            payload = stream.read(state.settings.javascript_max_bytes + 1)
        if source_map is None:
            map_payload = None
        else:
            with source_map.open("rb") as stream:
                map_payload = stream.read(state.settings.javascript_max_bytes + 1)
        result = asyncio.run(
            web_surface.analyze(
                workspace_id,
                engagement_id,
                payload,
                source_url=source_url,
                role=role,
                source_map=map_payload,
                actor="operator",
                correlation_id=uuid4(),
            )
        )
        _emit(ctx, result, summary=f"{result.import_id} templates={len(result.request_template_ids)}")
