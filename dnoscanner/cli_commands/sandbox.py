from __future__ import annotations

import asyncio
from uuid import UUID

import click

from dnoscanner.cli_support import _container, _emit, _ids, _state, _temporal_client
from dnoscanner.contracts.sandbox import NetworkProfile, SandboxBackend
from dnoscanner.domain.ids import (
    ArtifactId,
    BudgetId,
)
from dnoscanner.domain.secrets import SecretRef
from dnoscanner.infrastructure.temporal.workflows import IntentWorkflow


def register(cli: click.Group) -> None:
    @cli.group()
    def sandbox() -> None:
        pass

    @sandbox.command("doctor")
    @click.pass_context
    def sandbox_doctor(ctx: click.Context) -> None:
        state = _state(ctx)
        core = _container(state)
        providers = core.sandbox_providers or {}
        if SandboxBackend.FIRECRACKER not in providers:
            _emit(
                ctx,
                {
                    "backend": SandboxBackend.FIRECRACKER.value,
                    "available": False,
                    "detail": "Firecracker is not configured",
                },
            )

        async def run() -> list[dict[str, object]]:
            result: list[dict[str, object]] = []
            for backend, provider in providers.items():
                health = await provider.health()
                result.append(
                    {
                        "backend": backend.value,
                        "available": health.available,
                        "detail": health.detail,
                        "capabilities": provider.capabilities().model_dump(mode="json"),
                    }
                )
            return result

        _emit(ctx, asyncio.run(run()))

    @sandbox.command("run")
    @click.argument("image_digest")
    @click.argument("command", nargs=-1, required=True)
    @click.option("--budget", "budget_id", type=UUID, required=True)
    @click.option("--backend", type=click.Choice([item.value for item in SandboxBackend]), default="docker")
    @click.option("--input-artifact", "input_artifacts", type=UUID, multiple=True)
    @click.option("--secret", "secrets", multiple=True, help="Secret reference in id:version format")
    @click.option("--timeout", "timeout_seconds", type=click.FloatRange(1, 3600), default=30)
    @click.option("--network", type=click.Choice(["none", "scoped"]), default="none")
    @click.option("--max-network-requests", type=click.IntRange(1, 10_000), default=100)
    @click.option("--network-rps", type=click.FloatRange(0.01, 120), default=2.0)
    @click.option("--idempotency-key")
    @click.pass_context
    def sandbox_run(
        ctx: click.Context,
        image_digest: str,
        command: tuple[str, ...],
        budget_id: UUID,
        backend: str,
        input_artifacts: tuple[UUID, ...],
        secrets: tuple[str, ...],
        timeout_seconds: float,
        network: str,
        max_network_requests: int,
        network_rps: float,
        idempotency_key: str | None,
    ) -> None:
        state = _state(ctx)
        workspace_id, engagement_id = _ids(state)
        core = _container(state)
        sandbox_service = core.sandbox
        if sandbox_service is None:
            raise RuntimeError("Sandbox service is unavailable")
        secret_refs = []
        for value in secrets:
            identifier, separator, version = value.rpartition(":")
            if not separator:
                raise click.UsageError("Secret reference must use id:version")
            secret_refs.append(SecretRef(identifier, engagement_id, int(version)))

        async def run() -> dict[str, object]:
            submission = await sandbox_service.run(
                workspace_id,
                engagement_id,
                BudgetId(budget_id),
                backend=SandboxBackend(backend),
                image_digest=image_digest,
                command=command,
                input_artifact_ids=tuple(ArtifactId(item) for item in input_artifacts),
                secret_refs=tuple(secret_refs),
                network=NetworkProfile(
                    mode=network,
                    max_requests=max_network_requests,
                    requests_per_second=network_rps,
                ),
                timeout_seconds=timeout_seconds,
                idempotency_key=idempotency_key,
            )
            client = await _temporal_client(state)
            await client.start_workflow(
                IntentWorkflow.run,
                submission.input,
                id=submission.workflow_id,
                task_queue=state.settings.temporal.task_queue,
            )
            return {
                "workflow_id": submission.workflow_id,
                "action_id": str(submission.input.action.id),
                "approval_required": True,
                "duplicate": submission.duplicate,
            }

        result = asyncio.run(run())
        _emit(ctx, result, summary=f"{result['workflow_id']} action={result['action_id']} approval=required")
