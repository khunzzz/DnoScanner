from __future__ import annotations

from collections.abc import Callable
from uuid import UUID, uuid4

from dnoscanner.application.errors import AggregateNotFound
from dnoscanner.application.replay import ReplaySubmission
from dnoscanner.application.unit_of_work import UnitOfWork
from dnoscanner.contracts.events import EventEnvelope
from dnoscanner.contracts.sandbox import NetworkProfile, SandboxBackend, SandboxResources, TaskSpec
from dnoscanner.contracts.workflows import IntentWorkflowInput
from dnoscanner.domain.budget import Usage
from dnoscanner.domain.common import canonical_json
from dnoscanner.domain.engagement import EngagementState
from dnoscanner.domain.execution import Action, ActionSpec, Intent
from dnoscanner.domain.ids import ActionId, ArtifactId, BudgetId, EngagementId, TaskId, WorkspaceId, new_id
from dnoscanner.domain.secrets import SecretRef
from dnoscanner.ports.clock import Clock


class SandboxService:
    def __init__(self, uow_factory: Callable[[], UnitOfWork], clock: Clock) -> None:
        self._uow_factory = uow_factory
        self._clock = clock

    async def run(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        budget_id: BudgetId,
        *,
        backend: SandboxBackend,
        image_digest: str,
        command: tuple[str, ...],
        input_artifact_ids: tuple[ArtifactId, ...] = (),
        secret_refs: tuple[SecretRef, ...] = (),
        resources: SandboxResources | None = None,
        network: NetworkProfile | None = None,
        memory_id: UUID | None = None,
        approval_exempt: bool = False,
        timeout_seconds: float = 30,
        idempotency_key: str | None = None,
        actor: str = "operator",
        correlation_id: UUID | None = None,
    ) -> ReplaySubmission:
        correlation_id = correlation_id or uuid4()
        key = idempotency_key or uuid4().hex
        async with self._uow_factory() as uow:
            engagement = await uow.engagements.get(workspace_id, engagement_id)
            if engagement is None:
                raise AggregateNotFound("engagement", engagement_id)
            if engagement.state != EngagementState.RUNNING:
                raise ValueError("Engagement must be running")
            budget = await uow.budgets.get(workspace_id, budget_id)
            if budget is None:
                raise AggregateNotFound("budget", budget_id)
            artifacts = []
            for artifact_id in input_artifact_ids:
                artifact = await uow.artifacts.get(workspace_id, artifact_id)
                if artifact is None:
                    raise AggregateNotFound("artifact", artifact_id)
                artifacts.append(artifact)
            action_id = ActionId(new_id())
            now = self._clock.now()
            task = TaskSpec(
                id=TaskId(action_id),
                engagement_id=engagement_id,
                backend=backend,
                image_digest=image_digest,
                command=command,
                resources=resources or SandboxResources(),
                network=network or NetworkProfile(),
                timeout_seconds=timeout_seconds,
                input_artifacts=tuple(artifacts),
                secret_refs=secret_refs,
                memory_id=memory_id,
                created_at=now,
            )
            spec = ActionSpec.create(
                "sandbox.exec",
                f"sandbox://{backend.value}",
                {"task_json": canonical_json(task.model_dump(mode="json"))},
                side_effecting=True,
                approval_exempt=approval_exempt,
            )
            existing = await uow.executions.get_by_idempotency(workspace_id, engagement_id, key)
            if existing is not None:
                action = await uow.actions.get(workspace_id, existing.action_id)
                if action is None:
                    raise AggregateNotFound("action", existing.action_id)
                existing_task = TaskSpec.model_validate_json(action.spec.parameters["task_json"])
                if existing_task.fingerprint != task.fingerprint:
                    raise ValueError("Idempotency key is already bound to another sandbox task")
                return ReplaySubmission(
                    workflow_id=f"intent-{action.id}",
                    input=self._input(workspace_id, engagement_id, action, budget_id, budget.version, actor),
                    duplicate=True,
                )
            intent = Intent.propose(engagement_id, spec, (), created_at=now).accept(now)
            await uow.intents.add(workspace_id, intent)
            action = Action(
                id=action_id,
                engagement_id=engagement_id,
                intent_id=intent.id,
                spec=spec,
                idempotency_key=key,
                created_at=now,
            )
            await uow.events.append(
                workspace_id,
                EventEnvelope.create(
                    event_type="intent.accepted",
                    schema_version=1,
                    occurred_at=now,
                    workspace_id=workspace_id,
                    engagement_id=engagement_id,
                    aggregate_type="intent",
                    aggregate_id=intent.id,
                    aggregate_version=intent.version,
                    actor=actor,
                    correlation_id=correlation_id,
                    payload={
                        "action_hash": spec.fingerprint.value,
                        "action_kind": spec.kind,
                        "target": spec.target,
                        "sandbox": backend.value,
                    },
                ),
            )
            await uow.commit()
        return ReplaySubmission(
            workflow_id=f"intent-{action.id}",
            input=self._input(workspace_id, engagement_id, action, budget_id, budget.version, actor),
        )

    @staticmethod
    def _input(
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        action: Action,
        budget_id: BudgetId,
        budget_version: int,
        actor: str,
    ) -> IntentWorkflowInput:
        task = TaskSpec.model_validate_json(action.spec.parameters["task_json"])
        return IntentWorkflowInput(
            workspace_id=workspace_id,
            engagement_id=engagement_id,
            action=action,
            budget_id=budget_id,
            budget_version=budget_version,
            estimate=Usage(
                actions=1,
                side_effects=1,
                requests=task.network.max_requests if task.network.mode == "scoped" else 0,
            ),
            requires_approval=not action.spec.approval_exempt,
            actor=actor,
        )
