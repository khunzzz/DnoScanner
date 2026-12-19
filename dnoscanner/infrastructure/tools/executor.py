from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Any
from uuid import UUID

from jsonschema import ValidationError as JsonSchemaValidationError
from jsonschema import validate as validate_json_schema

from dnoscanner.application.unit_of_work import UnitOfWork
from dnoscanner.contracts.extensions import ExtensionManifest
from dnoscanner.contracts.sandbox import SandboxResources, TaskSpec
from dnoscanner.domain.engagement import Origin
from dnoscanner.domain.execution import Action, ActionSpec
from dnoscanner.domain.ids import TaskId, ToolLockId, WorkspaceId
from dnoscanner.infrastructure.sandbox.executor import SandboxExecutor
from dnoscanner.ports.clock import Clock
from dnoscanner.ports.execution import ExecutionContext, ExecutorOutcome, ExecutorResult


class GenericToolExecutor:
    def __init__(
        self,
        uow_factory: Callable[[], UnitOfWork],
        sandbox: SandboxExecutor,
        clock: Clock,
    ) -> None:
        self._uow_factory = uow_factory
        self._sandbox = sandbox
        self._clock = clock

    async def execute(
        self,
        action: Action,
        attempt: int,
        context: ExecutionContext | None = None,
    ) -> ExecutorResult:
        if context is None:
            raise ValueError("Tool execution requires context")
        try:
            manifest, parameters = await self._binding(action, context.workspace_id)
            execution = manifest.execution
            if execution is None:
                raise ValueError("Locked tool has no execution section")
            command = _render_command(execution.command, action, execution.output_name, parameters)
            if execution.network.mode == "scoped":
                Origin.parse(action.spec.target)
            task = TaskSpec(
                id=TaskId(action.id),
                engagement_id=action.engagement_id,
                backend=execution.backend,
                image_digest=manifest.image_digest,
                command=command,
                resources=SandboxResources(
                    cpu_milli=manifest.resources.cpu_milli,
                    memory_mb=manifest.resources.memory_mb,
                    storage_mb=manifest.resources.storage_mb,
                ),
                timeout_seconds=execution.timeout_seconds,
                network=execution.network,
                tool_name=manifest.name,
                tool_version=manifest.version,
                output_parser=execution.output_parser,
                created_at=self._clock.now(),
            )
        except (ValueError, JsonSchemaValidationError) as exc:
            return ExecutorResult(outcome=ExecutorOutcome.FAILED, reason=f"Tool binding rejected: {exc}")
        delegated = Action(
            id=action.id,
            engagement_id=action.engagement_id,
            intent_id=action.intent_id,
            spec=ActionSpec.create(
                "sandbox.exec",
                action.spec.target,
                {"task_json": task.model_dump_json()},
                side_effecting=execution.side_effecting,
            ),
            idempotency_key=action.idempotency_key,
            created_at=action.created_at,
        )
        return await self._sandbox.execute(delegated, attempt, context)

    async def _binding(
        self,
        action: Action,
        workspace_id: WorkspaceId,
    ) -> tuple[ExtensionManifest, dict[str, Any]]:
        parameters = action.spec.parameters
        lock_id = ToolLockId(UUID(str(parameters.get("lock_id"))))
        name = str(parameters.get("tool_name") or action.spec.kind.removeprefix("tool."))
        version = str(parameters.get("tool_version"))
        inputs = parameters.get("input")
        if not isinstance(inputs, dict):
            raise ValueError("Tool input must be an object")
        _reject_sensitive(inputs)
        async with self._uow_factory() as uow:
            lock = await uow.tool_locks.get(workspace_id, lock_id)
            await uow.commit()
        if lock is None:
            raise ValueError("Pinned tool lock is unavailable")
        locked = lock.tool(name, version)
        if locked is None:
            raise ValueError("Pinned tool version is unavailable")
        manifest = ExtensionManifest.model_validate_json(locked.manifest_json)
        validate_json_schema(inputs, json.loads(manifest.input_schema_json))
        return manifest, inputs


def _render_command(
    command: tuple[str, ...],
    action: Action,
    output_name: str,
    inputs: dict[str, Any],
) -> tuple[str, ...]:
    values = {
        "target": action.spec.target,
        "output": f"/work/outputs/{output_name}",
        "input_dir": "/work/inputs",
        "output_dir": "/work/outputs",
    }

    def replace(match: re.Match[str]) -> str:
        key = match.group(1)
        value = inputs.get(key.removeprefix("input.")) if key.startswith("input.") else values.get(key)
        if value is None or isinstance(value, list | dict):
            raise ValueError(f"Unknown or non-scalar tool placeholder: {key}")
        if isinstance(value, bool):
            return "true" if value else "false"
        return str(value)

    return tuple(re.sub(r"\{([^{}]+)\}", replace, item) for item in command)


def _reject_sensitive(value: object) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if any(marker in key.lower() for marker in ("password", "secret", "token", "cookie", "authorization")):
                raise ValueError("Tool inputs must not contain secret material")
            _reject_sensitive(item)
    elif isinstance(value, list):
        for item in value:
            _reject_sensitive(item)
