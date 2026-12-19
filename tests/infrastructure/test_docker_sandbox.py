from __future__ import annotations

import ipaddress
from datetime import datetime
from pathlib import Path

import pytest

from dnoscanner.contracts.sandbox import SandboxBackend, SandboxResources, SandboxStatus, TaskSpec
from dnoscanner.domain.ids import EngagementId, TaskId, new_id
from dnoscanner.infrastructure.artifacts.local import LocalArtifactStore
from dnoscanner.infrastructure.sandbox.docker import DockerSandboxProvider
from dnoscanner.infrastructure.secrets.memory import InMemorySecretVault

pytestmark = [pytest.mark.integration, pytest.mark.docker]
PYTHON_IMAGE = "python:3.12-bookworm@sha256:4209fae09a3e20afd863e528bfddc235da5fd5977983e1996cd54cc9a72e6267"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("backend", "runtime"),
    [
        (SandboxBackend.DOCKER, "runc"),
        pytest.param(SandboxBackend.GVISOR, "runsc", marks=pytest.mark.gvisor),
    ],
)
async def test_hardened_sandbox_executes_with_artifacts_and_secrets(
    backend: SandboxBackend,
    runtime: str,
    now: datetime,
    tmp_path: Path,
) -> None:
    artifacts = LocalArtifactStore(tmp_path / "artifacts")
    vault = InMemorySecretVault()
    engagement_id = EngagementId(new_id())
    artifact = await artifacts.put(engagement_id, b"input-data", "text/plain", "sandbox", created_at=now)
    secret = await vault.create(engagement_id, b"raw-sandbox-secret")
    provider = DockerSandboxProvider(tmp_path / "tasks", artifacts, vault, backend=backend, runtime=runtime)
    task = TaskSpec(
        id=TaskId(new_id()),
        engagement_id=engagement_id,
        backend=backend,
        image_digest=PYTHON_IMAGE,
        command=(
            "python",
            "-c",
            "import pathlib,socket; "
            "print(pathlib.Path('/work/inputs/0').read_text()); "
            "print(pathlib.Path('/run/secrets/0').read_text()); "
            "pathlib.Path('/work/outputs/result.txt').write_text('sandbox-result'); "
            "\ntry:\n socket.create_connection(('127.0.0.1', 9), timeout=0.2); print('network_available')\n"
            "except OSError: print('network_blocked')\n"
            "pathlib.Path('/etc/forbidden').write_text('x')",
        ),
        resources=SandboxResources(memory_mb=512),
        timeout_seconds=60,
        input_artifacts=(artifact,),
        secret_refs=(secret,),
        created_at=now,
    )

    result = await provider.run(task)

    assert result.status == SandboxStatus.FAILED
    assert result.exit_code != 0
    assert b"input-data" in result.stdout
    assert b"raw-sandbox-secret" in result.stdout
    assert b"network_blocked" in result.stdout
    assert result.outputs[0].payload == b"sandbox-result"
    assert result.receipt == f"dnoscanner-{task.id}"
    assert not (tmp_path / "tasks" / str(task.id)).exists()


@pytest.mark.asyncio
async def test_sandbox_timeout_stops_container(now: datetime, tmp_path: Path) -> None:
    provider = DockerSandboxProvider(
        tmp_path / "tasks",
        LocalArtifactStore(tmp_path / "artifacts"),
        InMemorySecretVault(),
    )
    task = TaskSpec(
        id=TaskId(new_id()),
        engagement_id=EngagementId(new_id()),
        backend=SandboxBackend.DOCKER,
        image_digest=PYTHON_IMAGE,
        command=("python", "-c", "import time; time.sleep(30)"),
        timeout_seconds=1,
        created_at=now,
    )

    result = await provider.run(task)

    assert result.status == SandboxStatus.TIMED_OUT
    assert not (tmp_path / "tasks" / str(task.id)).exists()


@pytest.mark.asyncio
async def test_sandbox_rejects_network_without_egress_profile(now: datetime) -> None:
    with pytest.raises(ValueError, match="none or scoped"):
        TaskSpec(
            id=TaskId(new_id()),
            engagement_id=EngagementId(new_id()),
            backend=SandboxBackend.DOCKER,
            image_digest=PYTHON_IMAGE,
            command=("python", "--version"),
            network={"mode": "bridge"},
            created_at=now,
        )


@pytest.mark.asyncio
async def test_scoped_egress_allows_only_policy_target_and_pins_connection(now: datetime, tmp_path: Path) -> None:
    import asyncio
    import json
    import shutil
    import subprocess
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from uuid import uuid4

    from dnoscanner.contracts.sandbox import NetworkProfile
    from dnoscanner.domain.engagement import Origin, Scope
    from dnoscanner.domain.ids import WorkspaceId
    from dnoscanner.ports.execution import ExecutionContext

    class TargetHandler(BaseHTTPRequestHandler):
        calls = 0

        def do_GET(self) -> None:
            type(self).calls += 1
            payload = b"egress-ok"
            self.send_response(200)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: object) -> None:
            return

    docker = shutil.which("docker")
    if docker is None:
        pytest.fail("Docker executable is required")
    gateway_process = await asyncio.to_thread(
        subprocess.run,
        [docker, "network", "inspect", "bridge", "--format", "{{(index .IPAM.Config 0).Gateway}}"],
        capture_output=True,
        text=True,
        check=True,
    )
    gateway = gateway_process.stdout.strip()
    server = ThreadingHTTPServer((gateway, 0), TargetHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    origin = Origin.parse(f"http://host.docker.internal:{server.server_port}")
    scope = Scope(
        version=1,
        authorization_confirmed=True,
        origins=(origin,),
        tcp_targets=(),
        networks=(ipaddress.ip_network(f"{gateway}/32"),),
    )
    provider = DockerSandboxProvider(
        tmp_path / "tasks",
        LocalArtifactStore(tmp_path / "artifacts"),
        InMemorySecretVault(),
        proxy_image=PYTHON_IMAGE,
    )
    task = TaskSpec(
        id=TaskId(new_id()),
        engagement_id=EngagementId(new_id()),
        backend=SandboxBackend.DOCKER,
        image_digest=PYTHON_IMAGE,
        command=(
            "python",
            "-c",
            "import urllib.request,urllib.error,socket; "
            f"print(urllib.request.urlopen('http://host.docker.internal:{server.server_port}/ok?token=raw-query-secret').read().decode()); "
            f"\ntry:\n urllib.request.urlopen('http://host.docker.internal:{server.server_port + 1}/denied')\n"
            "except urllib.error.HTTPError as e: print('status', e.code)\n"
            f"try:\n socket.create_connection(('{gateway}', {server.server_port}), timeout=1); print('direct_available')\n"
            "except OSError: print('direct_blocked')\n",
        ),
        network=NetworkProfile(mode="scoped", max_requests=10, requests_per_second=100),
        timeout_seconds=60,
        created_at=now,
    )
    context = ExecutionContext(workspace_id=WorkspaceId(new_id()), correlation_id=uuid4(), scope=scope)
    try:
        result = await provider.run(task, context)

        assert result.status == SandboxStatus.SUCCEEDED, result.stderr.decode()
        assert b"egress-ok" in result.stdout
        assert b"status 403" in result.stdout
        assert b"direct_blocked" in result.stdout
        assert TargetHandler.calls == 1
        assert len(result.network_requests) == 2
        allowed = next(item for item in result.network_requests if item.allowed)
        denied = next(item for item in result.network_requests if not item.allowed)
        assert allowed.resolved_ip == gateway
        assert allowed.path == "/ok?token=%5Bredacted%5D"
        assert denied.reason
        serialized = json.dumps([item.model_dump(mode="json") for item in result.network_requests])
        assert "raw-query-secret" not in serialized
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
        await asyncio.to_thread(
            subprocess.run,
            [docker, "rm", "-f", f"dnoscanner-{task.id}", f"dnoscanner-egress-{task.id}"],
            capture_output=True,
            check=False,
        )
        await asyncio.to_thread(
            subprocess.run,
            [docker, "network", "rm", f"dnoscanner-task-{task.id}"],
            capture_output=True,
            check=False,
        )


@pytest.mark.asyncio
async def test_persistent_memory_survives_task_containers(now: datetime, tmp_path: Path) -> None:
    provider = DockerSandboxProvider(
        tmp_path / "tasks",
        LocalArtifactStore(tmp_path / "artifacts"),
        InMemorySecretVault(),
    )
    memory_id = new_id()

    def task(command: str) -> TaskSpec:
        return TaskSpec(
            id=TaskId(new_id()),
            engagement_id=EngagementId(new_id()),
            backend=SandboxBackend.DOCKER,
            image_digest=PYTHON_IMAGE,
            command=("python", "-c", command),
            memory_id=memory_id,
            timeout_seconds=30,
            created_at=now,
        )

    first = await provider.run(task("from pathlib import Path; Path('/work/memory/NOTE.md').write_text('persistent')"))
    second = await provider.run(task("from pathlib import Path; print(Path('/work/memory/NOTE.md').read_text())"))

    assert first.status == SandboxStatus.SUCCEEDED
    assert second.status == SandboxStatus.SUCCEEDED
    assert second.stdout.strip() == b"persistent"


@pytest.mark.asyncio
async def test_docker_cancellation_stops_process_and_propagates(now: datetime, tmp_path: Path) -> None:
    import asyncio

    provider = DockerSandboxProvider(
        tmp_path / "tasks",
        LocalArtifactStore(tmp_path / "artifacts"),
        InMemorySecretVault(),
    )
    task = TaskSpec(
        id=TaskId(new_id()),
        engagement_id=EngagementId(new_id()),
        backend=SandboxBackend.DOCKER,
        image_digest=PYTHON_IMAGE,
        command=("python", "-c", "import time; time.sleep(60)"),
        timeout_seconds=120,
        created_at=now,
    )
    container = f"dnoscanner-{task.id}"
    operation = asyncio.create_task(provider.run(task))
    try:
        for _ in range(100):
            inspect = await provider._execute(
                "docker", "container", "inspect", "--format", "{{.State.Running}}", container
            )
            if inspect[0] == 0 and inspect[1].strip() == b"true":
                break
            await asyncio.sleep(0.1)
        else:
            operation.cancel()
            await operation
            pytest.fail("Sandbox container did not start")

        operation.cancel()
        with pytest.raises(asyncio.CancelledError):
            await operation

        stopped = await provider._execute("docker", "container", "inspect", "--format", "{{.State.Running}}", container)
        assert stopped[0] == 0
        assert stopped[1].strip() == b"false"
    finally:
        await provider._execute("docker", "rm", "-f", container)
