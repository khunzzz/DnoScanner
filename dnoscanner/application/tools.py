from __future__ import annotations

import json
from collections.abc import Callable
from uuid import UUID, uuid4

from jsonschema import Draft202012Validator
from jsonschema import validate as validate_json_schema
from pydantic import BaseModel, ConfigDict

from dnoscanner.application.errors import AggregateNotFound
from dnoscanner.application.unit_of_work import UnitOfWork
from dnoscanner.contracts.events import EventEnvelope
from dnoscanner.contracts.extensions import ExtensionManifest
from dnoscanner.contracts.submissions import ActionSubmission
from dnoscanner.contracts.workflows import IntentWorkflowInput
from dnoscanner.domain.budget import Usage
from dnoscanner.domain.common import Fingerprint, canonical_json, deterministic_id
from dnoscanner.domain.engagement import EngagementState, Origin
from dnoscanner.domain.errors import InvariantViolation
from dnoscanner.domain.execution import Action, ActionSpec, Intent
from dnoscanner.domain.ids import ActionId, BudgetId, EngagementId, ToolLockId, WorkspaceId
from dnoscanner.domain.tools import LockedTool, ToolLock
from dnoscanner.ports.clock import Clock
from dnoscanner.ports.extensions import ExtensionChecks


class ToolInstallResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    lock: ToolLock
    duplicate: bool = False


class WorkspaceToolService:
    def __init__(
        self,
        uow_factory: Callable[[], UnitOfWork],
        clock: Clock,
        checks: ExtensionChecks | None = None,
    ) -> None:
        self._uow_factory = uow_factory
        self._clock = clock
        self._checks = checks

    async def install(
        self,
        workspace_id: WorkspaceId,
        manifest: ExtensionManifest,
        *,
        core_version: str,
        actor: str,
        correlation_id: UUID,
    ) -> ToolInstallResult:
        if manifest.execution is None:
            raise ValueError("Tool manifest requires an execution section")
        if not manifest.compatible_with(core_version):
            raise ValueError("Tool is incompatible with this core")
        for schema in (manifest.input_schema_json, manifest.output_schema_json):
            Draft202012Validator.check_schema(json.loads(schema))
        if self._checks is not None:
            await self._checks.offline(manifest)
            await self._checks.sandbox(manifest)
            await self._checks.canary(manifest)
        locked = LockedTool(
            name=manifest.name,
            tool_version=manifest.version,
            manifest_json=canonical_json(manifest.model_dump(mode="json")),
            digest=Fingerprint.for_bytes(canonical_json(manifest.model_dump(mode="json")).encode()),
        )
        async with self._uow_factory() as uow:
            if await uow.workspaces.get(workspace_id, workspace_id) is None:
                raise AggregateNotFound("workspace", workspace_id)
            current = await self._current(uow, workspace_id)
            if current is not None:
                existing = current.tool(manifest.name, manifest.version)
                if existing is not None:
                    if existing != locked:
                        raise InvariantViolation("A locked tool version cannot change its manifest")
                    return ToolInstallResult(lock=current, duplicate=True)
            lock = ToolLock.create(
                workspace_id,
                (*(current.tools if current is not None else ()), locked),
                current.version + 1 if current is not None else 1,
                created_at=self._clock.now(),
            )
            await uow.tool_locks.add(workspace_id, lock)
            await uow.events.append(
                workspace_id,
                EventEnvelope.create(
                    event_type="tools.lock_created",
                    schema_version=1,
                    occurred_at=lock.created_at,
                    workspace_id=workspace_id,
                    aggregate_type="tool_lock",
                    aggregate_id=lock.id,
                    aggregate_version=lock.version,
                    actor=actor,
                    correlation_id=correlation_id,
                    payload={
                        "version": lock.version,
                        "tools": len(lock.tools),
                        "added": {"name": locked.name, "version": locked.tool_version, "digest": locked.digest.value},
                    },
                ),
            )
            await uow.commit()
        return ToolInstallResult(lock=lock)

    async def submit(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        budget_id: BudgetId,
        *,
        name: str,
        version: str,
        target: str,
        inputs: dict[str, object],
        lock_id: ToolLockId | None = None,
        idempotency_key: str | None = None,
        actor: str,
        correlation_id: UUID,
    ) -> ActionSubmission:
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
            lock = (
                await self._current(uow, workspace_id)
                if lock_id is None
                else await uow.tool_locks.get(workspace_id, lock_id)
            )
            if lock is None:
                raise ValueError("Tool lock is unavailable")
            locked = lock.tool(name, version)
            if locked is None:
                raise ValueError("Tool version is unavailable in the selected lock")
            manifest = ExtensionManifest.model_validate_json(locked.manifest_json)
            if manifest.execution is None:
                raise ValueError("Tool manifest requires an execution section")
            validate_json_schema(inputs, json.loads(manifest.input_schema_json))
            _reject_sensitive_input(inputs)
            origin = Origin.parse(target) if target.startswith(("http://", "https://")) else None
            if origin is not None and not engagement.scope.allows_origin(origin, self._clock.now()):
                raise ValueError("Tool target is outside scope")
            if manifest.execution.network.mode == "scoped" and origin is None:
                raise ValueError("Network tool target must be an HTTP(S) origin")
            parameters = {
                "lock_id": str(lock.id),
                "tool_name": name,
                "tool_version": version,
                "input": inputs,
            }
            spec = ActionSpec.create(
                f"tool.{name}",
                target,
                parameters,
                side_effecting=manifest.execution.side_effecting,
            )
            existing = await uow.executions.get_by_idempotency(workspace_id, engagement_id, key)
            if existing is not None:
                action = await uow.actions.get(workspace_id, existing.action_id)
                if action is None:
                    raise AggregateNotFound("action", existing.action_id)
                if action.spec != spec:
                    raise ValueError("Idempotency key is already bound to another tool action")
                return self._submission(workspace_id, engagement_id, action, budget.id, budget.version, origin, True)
            action_id = ActionId(deterministic_id("dnoscanner.tool.action.v1", (str(engagement_id), key)))
            existing_action = await uow.actions.get(workspace_id, action_id)
            if existing_action is not None:
                if existing_action.idempotency_key != key or existing_action.spec != spec:
                    raise ValueError("Idempotency key is already bound to another tool action")
                return self._submission(
                    workspace_id, engagement_id, existing_action, budget.id, budget.version, origin, True
                )
            now = self._clock.now()
            intent = Intent.propose(engagement_id, spec, (), created_at=now).accept(now)
            await uow.intents.add(workspace_id, intent)
            action = Action(
                action_id,
                engagement_id,
                intent.id,
                spec,
                key,
                now,
            )
            await uow.actions.add(workspace_id, action)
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
                        "tool": name,
                        "tool_version": version,
                    },
                ),
            )
            await uow.commit()
        return self._submission(workspace_id, engagement_id, action, budget.id, budget.version, origin, False)

    @staticmethod
    def _submission(
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        action: Action,
        budget_id: BudgetId,
        budget_version: int,
        origin: Origin | None,
        duplicate: bool,
    ) -> ActionSubmission:
        side_effecting = action.spec.side_effecting
        return ActionSubmission(
            workflow_id=f"intent-{action.id}",
            duplicate=duplicate,
            input=IntentWorkflowInput(
                workspace_id=workspace_id,
                engagement_id=engagement_id,
                action=action,
                budget_id=budget_id,
                budget_version=budget_version,
                estimate=Usage(actions=1, side_effects=int(side_effecting), requests=1),
                origin=origin,
                requires_approval=side_effecting,
                actor="operator",
            ),
        )

    async def current(self, workspace_id: WorkspaceId) -> ToolLock | None:
        async with self._uow_factory() as uow:
            result = await self._current(uow, workspace_id)
            await uow.commit()
        return result

    async def get(self, workspace_id: WorkspaceId, lock_id: ToolLockId) -> ToolLock | None:
        async with self._uow_factory() as uow:
            result = await uow.tool_locks.get(workspace_id, lock_id)
            await uow.commit()
        return result

    @staticmethod
    async def _current(uow: UnitOfWork, workspace_id: WorkspaceId) -> ToolLock | None:
        locks = await uow.tool_locks.list(workspace_id, workspace_id)
        return max(locks, key=lambda item: item.version) if locks else None


def _reject_sensitive_input(value: object) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if any(marker in key.lower() for marker in ("password", "secret", "token", "cookie", "authorization")):
                raise ValueError("Tool inputs must not contain secret material")
            _reject_sensitive_input(item)
    elif isinstance(value, list):
        for item in value:
            _reject_sensitive_input(item)
