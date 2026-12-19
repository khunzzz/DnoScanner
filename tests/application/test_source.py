from __future__ import annotations

from datetime import datetime
from pathlib import Path
from uuid import uuid4

import pytest

from dnoscanner.application.evidence import EvidenceService
from dnoscanner.application.source import SourceService
from dnoscanner.application.source_queries import SourceQueryService
from dnoscanner.domain.engagement import Engagement, Goal, Scope
from dnoscanner.domain.ids import new_id
from dnoscanner.infrastructure.artifacts.local import LocalArtifactStore
from dnoscanner.infrastructure.persistence.memory import InMemoryState, InMemoryUnitOfWork
from dnoscanner.infrastructure.source.local import LocalDirectorySourceProvider
from dnoscanner.infrastructure.source.python import PythonSourceAnalyzer


class FixedClock:
    def __init__(self, now: datetime) -> None:
        self.value = now

    def now(self) -> datetime:
        return self.value


@pytest.mark.asyncio
async def test_source_snapshot_extracts_routes_and_calls_without_executing_code(
    scope: Scope,
    now: datetime,
    tmp_path: Path,
) -> None:
    root = tmp_path / "source"
    root.mkdir()
    (root / "app.py").write_text(
        "from fastapi import FastAPI\n"
        "app = FastAPI()\n"
        "def load_user():\n    return None\n"
        "class OrderView:\n    pass\n"
        "@app.get('/orders')\n"
        "async def list_orders():\n"
        "    user = load_user()\n"
        "    return render(user)\n",
        encoding="utf-8",
    )
    state = InMemoryState()
    engagement = (
        Engagement.create(new_id(), "shop", scope, created_at=now)
        .with_goals((Goal.create("Source", "Route inventory"),), now)
        .mark_ready(now)
        .start(now)
    )
    async with InMemoryUnitOfWork(state) as uow:
        await uow.engagements.add(engagement.workspace_id, engagement)
        await uow.commit()
    artifacts = LocalArtifactStore(tmp_path / "artifacts")
    evidence = EvidenceService(lambda: InMemoryUnitOfWork(state), artifacts, FixedClock(now))
    service = SourceService(
        lambda: InMemoryUnitOfWork(state),
        LocalDirectorySourceProvider(),
        PythonSourceAnalyzer(),
        evidence,
        FixedClock(now),
    )

    result = await service.import_directory(
        engagement.workspace_id,
        engagement.id,
        root,
        role="analyst",
        actor="operator",
        correlation_id=uuid4(),
    )
    duplicate = await service.import_directory(
        engagement.workspace_id,
        engagement.id,
        root,
        role="analyst",
        actor="operator",
        correlation_id=uuid4(),
    )

    assert result.analysis.routes[0].method == "GET"
    assert result.analysis.routes[0].path == "/orders"
    call = next(item for item in result.analysis.calls if item.caller == "list_orders")
    assert call.callee == "load_user"
    assert duplicate.duplicate
    assert len(state.records["source_snapshot"]) == 1
    assert {item.name for item in result.analysis.symbols} >= {"load_user", "OrderView", "list_orders"}
    flow = next(item for item in result.analysis.dataflows if item.variable == "user" and item.sink == "render")
    assert flow.source == "load_user()"
    assert all(b"return render" not in event.to_canonical_bytes() for event in state.events)

    queries = SourceQueryService(lambda: InMemoryUnitOfWork(state), artifacts, PythonSourceAnalyzer())
    symbols = await queries.symbols(
        engagement.workspace_id, engagement.id, result.snapshot.id, role="analyst", query="orderview"
    )
    routes = await queries.routes(
        engagement.workspace_id, engagement.id, result.snapshot.id, role="analyst", method="GET"
    )
    flows = await queries.dataflows(
        engagement.workspace_id, engagement.id, result.snapshot.id, role="analyst", query="render"
    )
    assert [item.name for item in symbols] == ["OrderView"]
    assert [item.path for item in routes] == ["/orders"]
    assert flows == (flow,)
    with pytest.raises(PermissionError):
        await queries.symbols(engagement.workspace_id, engagement.id, result.snapshot.id, role="outsider")


@pytest.mark.asyncio
async def test_source_provider_rejects_symlinks(tmp_path: Path) -> None:
    root = tmp_path / "source"
    root.mkdir()
    (root / "app.py").write_text("pass\n", encoding="utf-8")
    (root / "linked.py").symlink_to(root / "app.py")

    with pytest.raises(ValueError, match="symlinks"):
        await LocalDirectorySourceProvider().snapshot(root)
