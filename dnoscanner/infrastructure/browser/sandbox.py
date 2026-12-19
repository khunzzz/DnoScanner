from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from dnoscanner.contracts.browser import BrowserCapture, BrowserCaptureRequest
from dnoscanner.contracts.sandbox import (
    NetworkProfile,
    SandboxResources,
    SandboxStatus,
    TaskSpec,
)
from dnoscanner.domain.ids import TaskId, new_id
from dnoscanner.ports.artifacts import ArtifactStore
from dnoscanner.ports.execution import ExecutionContext
from dnoscanner.ports.sandbox import SandboxProvider
from dnoscanner.ports.secrets import SecretVault


class BrowserSandboxError(RuntimeError):
    pass


class SandboxedBrowserEngine:
    def __init__(
        self,
        provider: SandboxProvider,
        artifacts: ArtifactStore,
        vault: SecretVault,
        image_digest: str,
    ) -> None:
        self._provider = provider
        self._artifacts = artifacts
        self._vault = vault
        self._image_digest = image_digest

    async def capture(self, request: BrowserCaptureRequest) -> BrowserCapture:
        capabilities = self._provider.capabilities()
        if not capabilities.network:
            raise BrowserSandboxError("Browser sandbox requires scoped network support")
        request_secret = await self._vault.create(
            request.engagement_id,
            request.model_dump_json().encode("utf-8"),
        )
        driver_path = Path(__file__).with_name("sandbox_driver.py")
        driver_artifact = await self._artifacts.put(
            request.engagement_id,
            await asyncio.to_thread(driver_path.read_bytes),
            "text/x-python",
            "browser-driver",
            acl=("public",),
        )
        task = TaskSpec(
            id=TaskId(new_id()),
            engagement_id=request.engagement_id,
            backend=capabilities.backend,
            image_digest=self._image_digest,
            command=(
                "python",
                "/work/inputs/0",
                "/run/secrets/0",
                "/work/outputs",
            ),
            resources=SandboxResources(memory_mb=1024, storage_mb=512, max_artifacts=10),
            timeout_seconds=request.timeout_seconds + 15,
            network=NetworkProfile(
                mode="scoped",
                max_requests=request.max_requests,
                requests_per_second=120,
            ),
            input_artifacts=(driver_artifact,),
            secret_refs=(request_secret,),
            created_at=datetime.now(UTC),
        )
        result = await self._provider.run(
            task,
            ExecutionContext(
                workspace_id=request.workspace_id,
                correlation_id=uuid4(),
                scope=request.scope,
            ),
        )
        if result.status != SandboxStatus.SUCCEEDED:
            raise BrowserSandboxError(f"Sandboxed browser capture failed with status {result.status.value}")
        outputs = {item.name: item.payload for item in result.outputs}
        try:
            metadata = json.loads(outputs["result.json"])
            screenshot = outputs["screenshot.png"]
            dom = outputs["dom.html"]
            trace = outputs.get("trace.zip")
        except (KeyError, ValueError) as exc:
            raise BrowserSandboxError("Sandboxed browser returned incomplete evidence") from exc
        if not isinstance(metadata, dict):
            raise BrowserSandboxError("Sandboxed browser metadata must be an object")
        return BrowserCapture(
            screenshot=screenshot,
            dom=dom,
            console=metadata.get("console", []),
            page_errors=metadata.get("page_errors", []),
            trace=trace,
            final_url=metadata["final_url"],
            title=metadata["title"],
            status_code=metadata["status_code"],
            request_count=metadata["request_count"],
            target_build=metadata["target_build"],
        )
