from __future__ import annotations

from datetime import datetime
from uuid import uuid4

import pytest

from dnoscanner.application.extensions import ExtensionRegistry
from dnoscanner.application.publications import ExtensionPublicationError, ExtensionPublicationService
from dnoscanner.contracts.extensions import ExtensionManifest
from dnoscanner.domain.ids import new_id
from dnoscanner.domain.publication import PublicationState
from dnoscanner.infrastructure.persistence.memory import InMemoryState, InMemoryUnitOfWork


class FixedClock:
    def __init__(self, now: datetime) -> None:
        self.value = now

    def now(self) -> datetime:
        return self.value


class RecordingChecks:
    def __init__(self, *, fail_sandbox: bool = False) -> None:
        self.calls: list[str] = []
        self.fail_sandbox = fail_sandbox

    async def offline(self, manifest: ExtensionManifest) -> None:
        self.calls.append("offline")

    async def sandbox(self, manifest: ExtensionManifest) -> None:
        self.calls.append("sandbox")
        if self.fail_sandbox:
            raise RuntimeError("sandbox token=do-not-expose")

    async def canary(self, manifest: ExtensionManifest) -> None:
        self.calls.append("canary")


def manifest() -> ExtensionManifest:
    return ExtensionManifest(
        api_version=1,
        name="test.extension",
        version="1.0.0",
        capabilities=("test",),
        input_schema_json="{}",
        output_schema_json="{}",
        platforms=("linux",),
        image_digest="sha256:" + "a" * 64,
    )


@pytest.mark.asyncio
async def test_extension_publication_enables_only_after_all_checks(now: datetime) -> None:
    state = InMemoryState()
    registry = ExtensionRegistry()
    checks = RecordingChecks()
    service = ExtensionPublicationService(lambda: InMemoryUnitOfWork(state), registry, checks, FixedClock(now))
    workspace_id = new_id()
    extension = manifest()

    published = await service.publish(
        workspace_id,
        extension,
        core_version="0.1.0",
        actor="operator",
        correlation_id=uuid4(),
    )
    repeated = await service.publish(
        workspace_id,
        extension,
        core_version="0.1.0",
        actor="operator",
        correlation_id=uuid4(),
    )

    assert published.state is PublicationState.ENABLED
    assert repeated == published
    assert checks.calls == ["offline", "sandbox", "canary"]
    assert registry.get(extension.name, extension.version, "0.1.0") == extension
    stored = next(iter(state.records["extension_publication"].values())).value
    assert stored == published
    events = [event for event in state.events if event.event_type == "extension.publication_updated"]
    assert [event.payload["state"] for event in events] == ["proposed", "validated", "canary", "enabled"]

    restored_registry = ExtensionRegistry()
    restored_checks = RecordingChecks()
    restored = await ExtensionPublicationService(
        lambda: InMemoryUnitOfWork(state), restored_registry, restored_checks, FixedClock(now)
    ).publish(
        workspace_id,
        extension,
        core_version="0.1.0",
        actor="operator",
        correlation_id=uuid4(),
    )
    assert restored.state is PublicationState.ENABLED
    assert restored_registry.get(extension.name, extension.version, "0.1.0") == extension
    assert restored_checks.calls == []


@pytest.mark.asyncio
async def test_extension_publication_rolls_back_without_leaking_check_error(now: datetime) -> None:
    state = InMemoryState()
    registry = ExtensionRegistry()
    service = ExtensionPublicationService(
        lambda: InMemoryUnitOfWork(state),
        registry,
        RecordingChecks(fail_sandbox=True),
        FixedClock(now),
    )
    workspace_id = new_id()

    with pytest.raises(ExtensionPublicationError) as caught:
        await service.publish(
            workspace_id,
            manifest(),
            core_version="0.1.0",
            actor="operator",
            correlation_id=uuid4(),
        )

    assert str(caught.value) == "Extension validation or canary failed"
    assert "do-not-expose" not in str(caught.value)
    assert registry.discover("test", "0.1.0") == ()
    stored = next(iter(state.records["extension_publication"].values())).value
    assert stored.state is PublicationState.ROLLED_BACK
    events = [event for event in state.events if event.event_type == "extension.publication_updated"]
    assert [event.payload["state"] for event in events] == ["proposed", "validated", "rolled_back"]
    assert all(b"do-not-expose" not in event.to_canonical_bytes() for event in state.events)
