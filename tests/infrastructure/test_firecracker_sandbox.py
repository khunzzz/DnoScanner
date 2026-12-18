from __future__ import annotations

import hashlib
import os
from datetime import datetime
from pathlib import Path

import pytest

from dnoscanner.contracts.sandbox import SandboxBackend, SandboxResources, SandboxStatus, TaskSpec
from dnoscanner.domain.ids import EngagementId, TaskId, new_id
from dnoscanner.infrastructure.artifacts.local import LocalArtifactStore
from dnoscanner.infrastructure.firecracker.image import FirecrackerImageBuilder
from dnoscanner.infrastructure.firecracker.provider import FirecrackerConfig, FirecrackerSandboxProvider
from dnoscanner.infrastructure.secrets.memory import InMemorySecretVault

pytestmark = pytest.mark.integration
IMAGE = "python:3.12-bookworm@sha256:4209fae09a3e20afd863e528bfddc235da5fd5977983e1996cd54cc9a72e6267"


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


@pytest.mark.asyncio
async def test_firecracker_executes_task_in_microvm(now: datetime) -> None:
    variable = os.getenv("DNOSCANNER_FIRECRACKER_TEST_ROOT")
    if not variable:
        pytest.skip("Set DNOSCANNER_FIRECRACKER_TEST_ROOT to the prepared Firecracker test root")
    root = Path(variable)
    executable = root / "firecracker"
    kernel = root / "vmlinux"
    rootfs = root / "rootfs.ext4"
    if not rootfs.exists():
        await FirecrackerImageBuilder(root / "build", go=os.getenv("GO", "go")).build(IMAGE, rootfs)
    artifacts = LocalArtifactStore(root / "artifacts")
    vault = InMemorySecretVault()
    engagement_id = EngagementId(new_id())
    artifact = await artifacts.put(engagement_id, b"microvm-input", "text/plain", "sandbox", created_at=now)
    secret = await vault.create(engagement_id, b"microvm-secret")
    provider = FirecrackerSandboxProvider(
        root / "tasks",
        FirecrackerConfig(
            executable=executable.resolve(),
            executable_sha256=sha256(executable),
            kernel=kernel.resolve(),
            kernel_sha256=sha256(kernel),
            rootfs=rootfs.resolve(),
            rootfs_sha256=sha256(rootfs),
            image_digest=IMAGE,
        ),
        artifacts,
        vault,
    )
    task = TaskSpec(
        id=TaskId(new_id()),
        engagement_id=engagement_id,
        backend=SandboxBackend.FIRECRACKER,
        image_digest=IMAGE,
        command=(
            "python",
            "-c",
            "import pathlib,socket; print('microvm-ok'); "
            "print(pathlib.Path('/work/inputs/0').read_text()); "
            "print(pathlib.Path('/run/secrets/0').read_text()); "
            "pathlib.Path('/work/outputs/result.txt').write_text('microvm-result'); "
            "\ntry:\n socket.create_connection(('172.17.0.1', 80), timeout=0.2); print('network_available')\n"
            "except OSError: print('network_blocked')",
        ),
        resources=SandboxResources(memory_mb=512),
        timeout_seconds=60,
        input_artifacts=(artifact,),
        secret_refs=(secret,),
        created_at=now,
    )

    result = await provider.run(task)

    log = root / "tasks" / str(task.id) / "firecracker.log"
    detail = (
        result.reason
        + "\n"
        + result.stderr.decode(errors="replace")
        + "\n"
        + (log.read_text(errors="replace")[-5000:] if log.exists() else "")
    )
    assert result.status == SandboxStatus.SUCCEEDED, detail
    assert b"microvm-ok" in result.stdout
    assert b"microvm-input" in result.stdout
    assert b"microvm-secret" in result.stdout
    assert b"network_blocked" in result.stdout
    assert result.outputs[0].payload == b"microvm-result"
    assert not (root / "tasks" / str(task.id)).exists()
