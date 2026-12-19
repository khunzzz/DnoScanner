from __future__ import annotations

from collections.abc import Callable

from dnoscanner.application.evidence import EvidenceService
from dnoscanner.application.observations import ObservationService
from dnoscanner.application.unit_of_work import UnitOfWork
from dnoscanner.contracts.events import EventEnvelope
from dnoscanner.contracts.sandbox import SandboxBackend, SandboxResult, SandboxStatus, TaskSpec
from dnoscanner.domain.budget import Usage
from dnoscanner.domain.common import deterministic_id
from dnoscanner.domain.evidence import EvidenceRole
from dnoscanner.domain.execution import Action, Observation
from dnoscanner.domain.ids import ArtifactId, EvidenceId, ObservationId
from dnoscanner.infrastructure.tools.parsing import normalize_tool_output
from dnoscanner.ports.clock import Clock
from dnoscanner.ports.execution import ExecutionContext, ExecutorOutcome, ExecutorResult
from dnoscanner.ports.sandbox import SandboxProvider

from .errors import SandboxError


class SandboxExecutor:
    def __init__(
        self,
        providers: dict[SandboxBackend, SandboxProvider],
        evidence: EvidenceService,
        observations: ObservationService,
        uow_factory: Callable[[], UnitOfWork],
        clock: Clock,
    ) -> None:
        self._providers = providers
        self._evidence = evidence
        self._observations = observations
        self._uow_factory = uow_factory
        self._clock = clock

    async def execute(
        self,
        action: Action,
        attempt: int,
        context: ExecutionContext | None = None,
    ) -> ExecutorResult:
        if context is None:
            raise ValueError("Sandbox execution requires context")
        task = TaskSpec.model_validate_json(action.spec.parameters["task_json"])
        observation_id = ObservationId(deterministic_id("dnoscanner.sandbox.observation.v1", (str(action.id), attempt)))
        existing = await self._existing_result(context, action, observation_id)
        if existing is not None:
            return existing
        provider = self._providers.get(task.backend)
        if provider is None:
            return ExecutorResult(
                outcome=ExecutorOutcome.FAILED,
                reason=f"Sandbox backend is unavailable: {task.backend.value}",
            )
        try:
            result = await provider.run(task, context)
        except SandboxError as exc:
            outcome = ExecutorOutcome.UNKNOWN if "reconciliation" in str(exc) else ExecutorOutcome.FAILED
            return ExecutorResult(outcome=outcome, reason=str(exc))
        evidence_ids = await self._capture(context, action, task, result)
        normalized = normalize_tool_output(task.output_parser, (item.payload for item in result.outputs))
        observation = Observation(
            id=observation_id,
            engagement_id=action.engagement_id,
            action_id=action.id,
            source=f"sandbox.{task.backend.value}",
            observed_at=self._clock.now(),
            evidence_ids=evidence_ids,
            summary=(
                f"{task.tool_name or 'Sandbox'} {task.backend.value} {result.status.value}; "
                f"exit={result.exit_code}; artifacts={len(result.outputs)}; normalized={len(normalized)}"
            ),
        )
        async with self._uow_factory() as uow:
            await self._observations.record_in_transaction(
                uow,
                context.workspace_id,
                observation,
                actor="executor",
                correlation_id=context.correlation_id,
            )
            for index, summary in enumerate(normalized):
                normalized_observation = Observation(
                    id=ObservationId(deterministic_id("dnoscanner.tool.observation.v1", (str(observation.id), index))),
                    engagement_id=action.engagement_id,
                    action_id=action.id,
                    source=f"tool.{task.tool_name or 'unknown'}",
                    observed_at=observation.observed_at,
                    evidence_ids=evidence_ids,
                    summary=summary,
                )
                await self._observations.record_in_transaction(
                    uow,
                    context.workspace_id,
                    normalized_observation,
                    actor="executor",
                    correlation_id=context.correlation_id,
                )
            await uow.events.append(
                context.workspace_id,
                EventEnvelope.create(
                    event_type="sandbox.completed",
                    schema_version=1,
                    occurred_at=observation.observed_at,
                    workspace_id=context.workspace_id,
                    engagement_id=action.engagement_id,
                    aggregate_type="observation",
                    aggregate_id=observation.id,
                    aggregate_version=1,
                    actor="executor",
                    correlation_id=context.correlation_id,
                    payload={
                        "action_id": str(action.id),
                        "backend": task.backend.value,
                        "status": result.status.value,
                        "exit_code": result.exit_code,
                        "duration_ms": result.duration_ms,
                        "output_truncated": result.output_truncated,
                        "output_count": len(result.outputs),
                        "normalized_count": len(normalized),
                        "network_count": len(result.network_requests),
                        "network_denied": sum(not item.allowed for item in result.network_requests),
                        "task_hash": task.fingerprint.value,
                        "evidence_ids": [str(item) for item in evidence_ids],
                    },
                ),
            )
            await uow.commit()
        outcome = {
            SandboxStatus.SUCCEEDED: ExecutorOutcome.SUCCEEDED,
            SandboxStatus.FAILED: ExecutorOutcome.FAILED,
            SandboxStatus.TIMED_OUT: ExecutorOutcome.FAILED,
            SandboxStatus.UNKNOWN: ExecutorOutcome.UNKNOWN,
        }[result.status]
        return ExecutorResult(
            outcome=outcome,
            actual=Usage(
                actions=1,
                side_effects=1,
                requests=sum(item.allowed for item in result.network_requests),
            ),
            receipt=result.receipt,
            observation_id=observation_id,
            reason=None if outcome == ExecutorOutcome.SUCCEEDED else f"Sandbox task {result.status.value}",
        )

    async def _capture(
        self,
        context: ExecutionContext,
        action: Action,
        task: TaskSpec,
        result: SandboxResult,
    ) -> tuple[EvidenceId, ...]:
        artifacts: list[tuple[str, bytes, str]] = [
            ("stdout", result.stdout, "text/plain"),
            ("stderr", result.stderr, "text/plain"),
        ]
        artifacts.extend(
            (f"output.{index}", item.payload, item.media_type) for index, item in enumerate(result.outputs)
        )
        evidence_ids = []
        for kind, payload, media_type in artifacts:
            evidence = await self._evidence.capture(
                context.workspace_id,
                action.engagement_id,
                payload,
                media_type,
                "sandbox",
                EvidenceRole.CONTEXT,
                f"sandbox.{task.backend.value}",
                source_action_id=action.id,
                asset_ids=(),
                scope_version=context.scope.version,
                target_build=task.image_digest,
                session_version="isolated",
                acl=("sensitive",),
                evidence_id=EvidenceId(deterministic_id("dnoscanner.sandbox.evidence.v1", (str(action.id), kind))),
                artifact_id=ArtifactId(deterministic_id("dnoscanner.sandbox.artifact.v1", (str(action.id), kind))),
                actor="executor",
                correlation_id=context.correlation_id,
            )
            evidence_ids.append(evidence.id)
        return tuple(evidence_ids)

    async def _existing_result(
        self,
        context: ExecutionContext,
        action: Action,
        observation_id: ObservationId,
    ) -> ExecutorResult | None:
        async with self._uow_factory() as uow:
            observation = await uow.observations.get(context.workspace_id, observation_id)
            events = await uow.events.list(context.workspace_id, action.engagement_id)
            await uow.commit()
        if observation is None:
            return None
        event = next(
            (
                item
                for item in reversed(events)
                if item.event_type == "sandbox.completed" and item.aggregate_id == observation.id
            ),
            None,
        )
        if event is None:
            return None
        status = SandboxStatus(event.payload["status"])
        outcome = {
            SandboxStatus.SUCCEEDED: ExecutorOutcome.SUCCEEDED,
            SandboxStatus.FAILED: ExecutorOutcome.FAILED,
            SandboxStatus.TIMED_OUT: ExecutorOutcome.FAILED,
            SandboxStatus.UNKNOWN: ExecutorOutcome.UNKNOWN,
        }[status]
        return ExecutorResult(
            outcome=outcome,
            actual=Usage(
                actions=1,
                side_effects=1,
                requests=int(event.payload.get("network_count", 0)),
            ),
            receipt=f"dnoscanner-{action.id}",
            observation_id=observation.id,
        )
