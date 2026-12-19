from __future__ import annotations

from datetime import datetime
from pathlib import Path
from uuid import uuid4

import pytest

from dnoscanner.application.evidence import EvidenceService
from dnoscanner.application.observations import ObservationService
from dnoscanner.contracts.extensions import ExtensionManifest, ToolExecution
from dnoscanner.contracts.sandbox import (
    SandboxBackend,
    SandboxCapabilities,
    SandboxOutput,
    SandboxResult,
    SandboxStatus,
)
from dnoscanner.domain.common import Fingerprint, canonical_json
from dnoscanner.domain.engagement import Scope
from dnoscanner.domain.execution import Action, ActionSpec
from dnoscanner.domain.ids import ToolLockId
from dnoscanner.domain.tools import LockedTool, ToolLock
from dnoscanner.infrastructure.artifacts.local import LocalArtifactStore
from dnoscanner.infrastructure.persistence.memory import InMemoryState, InMemoryUnitOfWork
from dnoscanner.infrastructure.sandbox.executor import SandboxExecutor
from dnoscanner.infrastructure.tools.executor import GenericToolExecutor
from dnoscanner.infrastructure.tools.parsing import normalize_tool_output
from dnoscanner.ports.execution import ExecutionContext, ExecutorOutcome


class FixedClock:
    def __init__(self, now: datetime) -> None:
        self.value = now

    def now(self) -> datetime:
        return self.value


class Provider:
    def __init__(self) -> None:
        self.tasks = []

    def capabilities(self) -> SandboxCapabilities:
        return SandboxCapabilities(backend=SandboxBackend.GVISOR, hardened=True)

    async def run(self, task, context=None) -> SandboxResult:
        self.tasks.append(task)
        return SandboxResult(
            status=SandboxStatus.SUCCEEDED,
            exit_code=0,
            outputs=(
                SandboxOutput(
                    name="result.jsonl",
                    payload=b'{"template-id":"test-id","info":{"name":"Test exposure"},"matched-at":"https://example.com"}\n',
                ),
            ),
            receipt="receipt",
            duration_ms=1,
        )


def locked_tool() -> LockedTool:
    manifest = ExtensionManifest(
        api_version=1,
        name="nuclei",
        version="1.0.0",
        capabilities=("http.scan",),
        input_schema_json='{"type":"object"}',
        output_schema_json='{"type":"object"}',
        platforms=("linux",),
        image_digest="sha256:" + "a" * 64,
        execution=ToolExecution(
            command=("nuclei", "-target", "{target}", "-jsonl", "-o", "{output}"),
            output_parser="nuclei-jsonl",
            output_name="result.jsonl",
        ),
    )
    manifest_json = canonical_json(manifest.model_dump(mode="json"))
    return LockedTool("nuclei", "1.0.0", manifest_json, Fingerprint.for_bytes(manifest_json.encode()))


@pytest.mark.asyncio
async def test_generic_tool_executes_pinned_manifest_and_normalizes_output(
    scope: Scope, now: datetime, tmp_path: Path
) -> None:
    state = InMemoryState()
    lock = ToolLock.create(ToolLockId(uuid4()), (locked_tool(),), 1, created_at=now)
    async with InMemoryUnitOfWork(state) as uow:
        await uow.tool_locks.add(lock.workspace_id, lock)
        await uow.commit()
    provider = Provider()
    artifacts = LocalArtifactStore(tmp_path)
    clock = FixedClock(now)
    sandbox = SandboxExecutor(
        {SandboxBackend.GVISOR: provider},
        EvidenceService(lambda: InMemoryUnitOfWork(state), artifacts, clock),
        ObservationService(lambda: InMemoryUnitOfWork(state), clock),
        lambda: InMemoryUnitOfWork(state),
        clock,
    )
    executor = GenericToolExecutor(lambda: InMemoryUnitOfWork(state), sandbox, clock)
    engagement_id = uuid4()
    intent_id = uuid4()
    spec = ActionSpec.create(
        "tool.nuclei",
        scope.origins[0].key,
        {
            "lock_id": str(lock.id),
            "tool_name": "nuclei",
            "tool_version": "1.0.0",
            "input": {},
        },
    )
    action = Action.create(engagement_id, intent_id, spec, created_at=now)

    result = await executor.execute(
        action,
        1,
        ExecutionContext(workspace_id=lock.workspace_id, correlation_id=uuid4(), scope=scope),
    )

    assert result.outcome == ExecutorOutcome.SUCCEEDED
    assert len(provider.tasks) == 1
    assert provider.tasks[0].command[-3:] == ("-jsonl", "-o", "/work/outputs/result.jsonl")
    assert scope.origins[0].key in provider.tasks[0].command
    async with InMemoryUnitOfWork(state) as uow:
        observations = await uow.observations.list(lock.workspace_id, engagement_id)
        await uow.commit()
    assert len(observations) == 2
    assert any("Nuclei candidate (requires verification): test-id" in item.summary for item in observations)


def test_builtin_output_parsers_produce_bounded_facts() -> None:
    nuclei = normalize_tool_output("nuclei-jsonl", [b'{"template-id":"x","host":"https://example.com"}\n'])
    httpx = normalize_tool_output("httpx-jsonl", [b'{"url":"https://example.com","status_code":200}\n'])
    nmap = normalize_tool_output(
        "nmap-xml",
        [
            b'<nmaprun><host><address addr="192.0.2.1"/><ports><port portid="443" protocol="tcp"><state state="open"/></port></ports></host></nmaprun>'
        ],
    )
    ffuf = normalize_tool_output("ffuf-json", [b'{"results":[{"url":"https://example.com/admin","status":200}]}'])

    assert "requires verification" in nuclei[0]
    assert "status=200" in httpx[0]
    assert nmap == ("Open service: 192.0.2.1:443/tcp",)
    assert "https://example.com/admin" in ffuf[0]
