from __future__ import annotations

from datetime import datetime
from uuid import uuid4

import pytest

from dnoscanner.application.tools import WorkspaceToolService
from dnoscanner.contracts.extensions import ExtensionManifest, ToolExecution
from dnoscanner.domain.budget import BudgetAccount, Usage
from dnoscanner.domain.engagement import Engagement, Goal, Scope, Workspace
from dnoscanner.domain.errors import InvariantViolation
from dnoscanner.infrastructure.persistence.memory import InMemoryState, InMemoryUnitOfWork


class FixedClock:
    def __init__(self, now: datetime) -> None:
        self.value = now

    def now(self) -> datetime:
        return self.value


def manifest(command: tuple[str, ...] = ("tool", "{target}")) -> ExtensionManifest:
    return ExtensionManifest(
        api_version=1,
        name="example-tool",
        version="1.0.0",
        capabilities=("http.scan",),
        input_schema_json='{"type":"object"}',
        output_schema_json='{"type":"object"}',
        platforms=("linux",),
        image_digest="sha256:" + "a" * 64,
        execution=ToolExecution(command=command, output_parser="none"),
    )


@pytest.mark.asyncio
async def test_tool_lock_is_immutable_and_idempotent(now: datetime) -> None:
    state = InMemoryState()
    workspace = Workspace.create("client")
    async with InMemoryUnitOfWork(state) as uow:
        await uow.workspaces.add(workspace.id, workspace)
        await uow.commit()
    service = WorkspaceToolService(lambda: InMemoryUnitOfWork(state), FixedClock(now))

    installed = await service.install(
        workspace.id,
        manifest(),
        core_version="0.1.0",
        actor="operator",
        correlation_id=uuid4(),
    )
    duplicate = await service.install(
        workspace.id,
        manifest(),
        core_version="0.1.0",
        actor="operator",
        correlation_id=uuid4(),
    )

    assert installed.lock.version == 1
    assert installed.lock.tools[0].name == "example-tool"
    assert duplicate.duplicate is True and duplicate.lock.id == installed.lock.id
    assert await service.get(workspace.id, installed.lock.id) == installed.lock

    with pytest.raises(InvariantViolation, match="cannot change"):
        await service.install(
            workspace.id,
            manifest(("other-tool", "{target}")),
            core_version="0.1.0",
            actor="operator",
            correlation_id=uuid4(),
        )


@pytest.mark.asyncio
async def test_new_tool_version_creates_new_lock_and_preserves_history(now: datetime) -> None:
    state = InMemoryState()
    workspace = Workspace.create("client")
    async with InMemoryUnitOfWork(state) as uow:
        await uow.workspaces.add(workspace.id, workspace)
        await uow.commit()
    service = WorkspaceToolService(lambda: InMemoryUnitOfWork(state), FixedClock(now))
    first = await service.install(
        workspace.id, manifest(), core_version="0.1.0", actor="operator", correlation_id=uuid4()
    )
    updated = manifest().model_copy(update={"version": "1.1.0"})
    second = await service.install(
        workspace.id, updated, core_version="0.1.0", actor="operator", correlation_id=uuid4()
    )

    assert second.lock.version == 2
    assert len(second.lock.tools) == 2
    assert await service.current(workspace.id) == second.lock
    assert await service.get(workspace.id, first.lock.id) == first.lock


@pytest.mark.asyncio
async def test_tool_submission_uses_current_lock_and_idempotency(scope: Scope, now: datetime) -> None:
    state = InMemoryState()
    workspace = Workspace.create("client")
    engagement = (
        Engagement.create(workspace.id, "shop", scope, created_at=now)
        .with_goals((Goal.create("Scan", "Evidence"),), now)
        .mark_ready(now)
        .start(now)
    )
    budget = BudgetAccount.create(engagement.id, Usage(actions=2), created_at=now)
    async with InMemoryUnitOfWork(state) as uow:
        await uow.workspaces.add(workspace.id, workspace)
        await uow.engagements.add(workspace.id, engagement)
        await uow.budgets.add(workspace.id, budget)
        await uow.commit()
    service = WorkspaceToolService(lambda: InMemoryUnitOfWork(state), FixedClock(now))
    installed = await service.install(
        workspace.id, manifest(), core_version="0.1.0", actor="operator", correlation_id=uuid4()
    )

    first = await service.submit(
        workspace.id,
        engagement.id,
        budget.id,
        name="example-tool",
        version="1.0.0",
        target=scope.origins[0].key,
        inputs={},
        idempotency_key="stable-tool-run",
        actor="operator",
        correlation_id=uuid4(),
    )
    repeated = await service.submit(
        workspace.id,
        engagement.id,
        budget.id,
        name="example-tool",
        version="1.0.0",
        target=scope.origins[0].key,
        inputs={},
        idempotency_key="stable-tool-run",
        actor="operator",
        correlation_id=uuid4(),
    )

    assert first.input.action.spec.kind == "tool.example-tool"
    assert first.input.action.spec.parameters["lock_id"] == str(installed.lock.id)
    assert repeated.duplicate is True
    assert repeated.input.action.id == first.input.action.id
