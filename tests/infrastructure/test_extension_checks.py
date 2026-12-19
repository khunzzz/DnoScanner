from __future__ import annotations

from datetime import datetime

import pytest

from dnoscanner.contracts.extensions import ExtensionManifest
from dnoscanner.contracts.sandbox import (
    SandboxBackend,
    SandboxCapabilities,
    SandboxResult,
    SandboxStatus,
    TaskSpec,
)
from dnoscanner.infrastructure.extensions import SandboxExtensionChecks


class FixedClock:
    def __init__(self, now: datetime) -> None:
        self.value = now

    def now(self) -> datetime:
        return self.value


class Provider:
    def __init__(self, *, hardened: bool = True, status: SandboxStatus = SandboxStatus.SUCCEEDED) -> None:
        self.hardened = hardened
        self.status = status
        self.tasks: list[TaskSpec] = []

    def capabilities(self) -> SandboxCapabilities:
        return SandboxCapabilities(backend=SandboxBackend.GVISOR, hardened=self.hardened)

    async def run(self, task: TaskSpec, context=None) -> SandboxResult:
        self.tasks.append(task)
        return SandboxResult(
            status=self.status,
            exit_code=0 if self.status == SandboxStatus.SUCCEEDED else 1,
            receipt="receipt",
            duration_ms=1,
            stderr=b"private-check-output",
        )


def manifest() -> ExtensionManifest:
    return ExtensionManifest(
        api_version=1,
        name="test.extension",
        version="1.0.0",
        capabilities=("test",),
        input_schema_json='{"type":"object"}',
        output_schema_json="{}",
        platforms=("linux",),
        image_digest="sha256:" + "a" * 64,
    )


@pytest.mark.asyncio
async def test_extension_checks_validate_schema_and_run_networkless_hardened_canary(now: datetime) -> None:
    provider = Provider()
    checks = SandboxExtensionChecks(provider, SandboxBackend.GVISOR, FixedClock(now))

    await checks.offline(manifest())
    await checks.sandbox(manifest())
    await checks.canary(manifest())

    assert [task.command for task in provider.tasks] == [
        ("extension-check", "--offline"),
        ("extension-check", "--canary"),
    ]
    assert all(task.network.mode == "none" and not task.secret_refs for task in provider.tasks)
    assert all(task.image_digest == manifest().image_digest for task in provider.tasks)


@pytest.mark.asyncio
async def test_extension_checks_reject_invalid_schema_and_unhardened_provider(now: datetime) -> None:
    invalid = manifest().model_copy(update={"input_schema_json": '{"type":"unknown"}'})
    provider = Provider()
    checks = SandboxExtensionChecks(provider, SandboxBackend.GVISOR, FixedClock(now))

    with pytest.raises(ValueError) as caught:
        await checks.offline(invalid)
    assert str(caught.value) == "Extension schema is invalid"
    with pytest.raises(ValueError, match="hardened"):
        await SandboxExtensionChecks(Provider(hardened=False), SandboxBackend.DOCKER, FixedClock(now)).offline(
            manifest()
        )
    assert provider.tasks == []


@pytest.mark.asyncio
async def test_extension_check_failure_does_not_expose_process_output(now: datetime) -> None:
    checks = SandboxExtensionChecks(Provider(status=SandboxStatus.FAILED), SandboxBackend.GVISOR, FixedClock(now))

    with pytest.raises(RuntimeError, match=r"^Extension offline check failed$"):
        await checks.sandbox(manifest())
