from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from uuid import uuid4

import pytest

from dnoscanner.contracts.browser import BrowserCaptureRequest
from dnoscanner.contracts.sandbox import (
    SandboxBackend,
    SandboxCapabilities,
    SandboxOutput,
    SandboxResult,
    SandboxStatus,
)
from dnoscanner.domain.engagement import Scope
from dnoscanner.infrastructure.artifacts.local import LocalArtifactStore
from dnoscanner.infrastructure.browser.sandbox import BrowserSandboxError, SandboxedBrowserEngine
from dnoscanner.infrastructure.secrets.memory import InMemorySecretVault
from dnoscanner.ports.sandbox import SandboxHealth


class FakeSandboxProvider:
    def __init__(self, artifacts: LocalArtifactStore, vault: InMemorySecretVault) -> None:
        self.artifacts = artifacts
        self.vault = vault
        self.task = None
        self.context = None

    def capabilities(self) -> SandboxCapabilities:
        return SandboxCapabilities(backend=SandboxBackend.DOCKER, hardened=False, network=True)

    async def health(self) -> SandboxHealth:
        return SandboxHealth(available=True)

    async def run(self, task, context) -> SandboxResult:
        self.task = task
        self.context = context
        request = json.loads(await self.vault.material(task.secret_refs[0], capability="browser.use"))
        assert request["storage_state"]["cookies"][0]["value"] == "private-session"
        return SandboxResult(
            status=SandboxStatus.SUCCEEDED,
            receipt="sandbox-1",
            duration_ms=1,
            outputs=(
                SandboxOutput(
                    name="result.json",
                    payload=json.dumps(
                        {
                            "console": [],
                            "page_errors": [],
                            "final_url": request["url"],
                            "title": "Account",
                            "status_code": 200,
                            "request_count": 1,
                            "target_build": "build-1",
                        }
                    ).encode(),
                ),
                SandboxOutput(name="screenshot.png", payload=b"png"),
                SandboxOutput(name="dom.html", payload=b"dom"),
                SandboxOutput(name="trace.zip", payload=b"trace"),
            ),
        )


@pytest.mark.asyncio
async def test_sandboxed_browser_uses_scoped_task_and_restores_evidence(
    scope: Scope, now: datetime, tmp_path: Path
) -> None:
    artifacts = LocalArtifactStore(tmp_path)
    provider = FakeSandboxProvider(artifacts, InMemorySecretVault())
    engine = SandboxedBrowserEngine(provider, artifacts, provider.vault, "sha256:" + "a" * 64)
    request = BrowserCaptureRequest(
        workspace_id=uuid4(),
        engagement_id=uuid4(),
        url="https://example.com/account",
        role="user_a",
        scope=scope,
        storage_state={"cookies": [{"name": "session", "value": "private-session"}]},
        trace=True,
    )

    capture = await engine.capture(request)

    assert capture.screenshot == b"png"
    assert capture.trace == b"trace"
    assert provider.context.workspace_id == request.workspace_id
    assert provider.context.scope == request.scope
    assert provider.task.network.mode == "scoped"
    assert provider.task.input_artifacts[0].acl == ("public",)
    assert len(provider.task.secret_refs) == 1


@pytest.mark.asyncio
async def test_sandboxed_browser_requires_scoped_network(scope: Scope, now: datetime, tmp_path: Path) -> None:
    artifacts = LocalArtifactStore(tmp_path)
    provider = FakeSandboxProvider(artifacts, InMemorySecretVault())
    engine = SandboxedBrowserEngine(provider, artifacts, provider.vault, "sha256:" + "a" * 64)
    provider.capabilities = lambda: SandboxCapabilities(backend=SandboxBackend.DOCKER, hardened=False, network=False)
    request = BrowserCaptureRequest(
        workspace_id=uuid4(),
        engagement_id=uuid4(),
        url="https://example.com/account",
        role="anonymous",
        scope=scope,
    )

    with pytest.raises(BrowserSandboxError, match="scoped network"):
        await engine.capture(request)


BROWSER_IMAGE = os.getenv("DNOSCANNER_BROWSER_TEST_IMAGE", "")
PROXY_IMAGE = "python:3.12-bookworm@sha256:4209fae09a3e20afd863e528bfddc235da5fd5977983e1996cd54cc9a72e6267"


@pytest.mark.integration
@pytest.mark.docker
@pytest.mark.browser
@pytest.mark.asyncio
async def test_real_browser_capture_runs_inside_scoped_sandbox(tmp_path: Path) -> None:
    if not BROWSER_IMAGE:
        pytest.skip("Set DNOSCANNER_BROWSER_TEST_IMAGE to the pinned sandbox browser image ID")

    import ipaddress
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from dnoscanner.domain.engagement import Origin
    from dnoscanner.infrastructure.sandbox.docker import DockerSandboxProvider

    class TargetHandler(BaseHTTPRequestHandler):
        calls = 0
        outside_port = 0

        def do_GET(self) -> None:
            type(self).calls += 1
            body = (
                f"<html><head><title>Sandbox account</title></head>"
                f"<body>safe<img src='http://127.0.0.1:{type(self).outside_port}/pixel'></body></html>"
            ).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Target-Build", "sandbox-build-1")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return

    class OutsideHandler(TargetHandler):
        calls = 0

    vault = InMemorySecretVault()
    provider = DockerSandboxProvider(
        tmp_path / "tasks",
        LocalArtifactStore(tmp_path / "artifacts"),
        vault,
        proxy_image=PROXY_IMAGE,
    )
    gateway_process = await provider._execute(
        "docker", "network", "inspect", "bridge", "--format", "{{(index .IPAM.Config 0).Gateway}}"
    )
    if gateway_process[0] != 0:
        pytest.fail("Cannot determine Docker gateway")
    gateway = gateway_process[1].decode().strip()
    server = ThreadingHTTPServer((gateway, 0), TargetHandler)
    outside = ThreadingHTTPServer((gateway, 0), OutsideHandler)
    TargetHandler.outside_port = outside.server_port
    TargetHandler.calls = 0
    OutsideHandler.calls = 0
    threads = [threading.Thread(target=item.serve_forever, daemon=True) for item in (server, outside)]
    for thread in threads:
        thread.start()
    try:
        origin = Origin.parse(f"http://{gateway}:{server.server_port}")
        scope = Scope(
            version=1,
            authorization_confirmed=True,
            origins=(origin,),
            tcp_targets=(),
            networks=(ipaddress.ip_network(f"{gateway}/32"),),
        )
        capture = await SandboxedBrowserEngine(
            provider,
            LocalArtifactStore(tmp_path / "artifacts"),
            vault,
            BROWSER_IMAGE,
        ).capture(
            BrowserCaptureRequest(
                workspace_id=uuid4(),
                engagement_id=uuid4(),
                url=f"{origin.key}/account",
                role="anonymous",
                scope=scope,
                max_requests=10,
            )
        )

        assert capture.status_code == 200
        assert capture.screenshot.startswith(b"\x89PNG")
        assert capture.target_build == "sandbox-build-1"
        assert capture.request_count == 1
        assert TargetHandler.calls == 1
        assert OutsideHandler.calls == 0
    finally:
        server.shutdown()
        outside.shutdown()
        for thread in threads:
            thread.join()
        server.server_close()
        outside.server_close()
