from __future__ import annotations

import json
import sys

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

from dnoscanner.contracts.extensions import ExtensionManifest
from dnoscanner.contracts.sandbox import NetworkProfile, SandboxBackend, SandboxResources, SandboxStatus, TaskSpec
from dnoscanner.domain.common import deterministic_id
from dnoscanner.domain.ids import EngagementId, TaskId
from dnoscanner.ports.clock import Clock
from dnoscanner.ports.sandbox import SandboxProvider


class SandboxExtensionChecks:
    def __init__(
        self,
        provider: SandboxProvider,
        backend: SandboxBackend,
        clock: Clock,
    ) -> None:
        self._provider = provider
        self._backend = backend
        self._clock = clock

    async def offline(self, manifest: ExtensionManifest) -> None:
        if manifest.api_version != 1:
            raise ValueError("Unsupported extension API version")
        if not any(sys.platform.startswith(platform) for platform in manifest.platforms):
            raise ValueError("Extension does not support this platform")
        if not self._provider.capabilities().hardened:
            raise ValueError("Extension publication requires a hardened sandbox")
        try:
            for schema in (manifest.input_schema_json, manifest.output_schema_json):
                Draft202012Validator.check_schema(json.loads(schema))
        except SchemaError as exc:
            raise ValueError("Extension schema is invalid") from exc
        SandboxResources(
            cpu_milli=manifest.resources.cpu_milli,
            memory_mb=manifest.resources.memory_mb,
            storage_mb=manifest.resources.storage_mb,
        )

    async def sandbox(self, manifest: ExtensionManifest) -> None:
        await self._run(manifest, "offline", manifest.validation_command)

    async def canary(self, manifest: ExtensionManifest) -> None:
        await self._run(manifest, "canary", manifest.canary_command)

    async def _run(
        self,
        manifest: ExtensionManifest,
        phase: str,
        command: tuple[str, ...],
    ) -> None:
        task_id = TaskId(deterministic_id("dnoscanner.extension.check.v1", (manifest.name, manifest.version, phase)))
        task = TaskSpec(
            id=task_id,
            engagement_id=EngagementId(deterministic_id("dnoscanner.extension.workspace.v1", manifest.name)),
            backend=self._backend,
            image_digest=manifest.image_digest,
            command=command,
            resources=SandboxResources(
                cpu_milli=manifest.resources.cpu_milli,
                memory_mb=manifest.resources.memory_mb,
                storage_mb=manifest.resources.storage_mb,
            ),
            timeout_seconds=60,
            network=NetworkProfile(mode="none"),
            created_at=self._clock.now(),
        )
        result = await self._provider.run(task)
        if result.status != SandboxStatus.SUCCEEDED or result.exit_code != 0 or result.output_truncated:
            raise RuntimeError(f"Extension {phase} check failed")
