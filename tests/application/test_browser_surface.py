from __future__ import annotations

from datetime import datetime
from pathlib import Path
from uuid import uuid4

import pytest

from dnoscanner.application.browser_surface import BrowserSurfaceService
from dnoscanner.application.evidence import EvidenceService
from dnoscanner.contracts.browser import BrowserCapture, BrowserForm
from dnoscanner.domain.engagement import Engagement, Goal, Scope
from dnoscanner.domain.execution import Action, ActionSpec
from dnoscanner.domain.ids import AssetId, EvidenceId
from dnoscanner.infrastructure.artifacts.local import LocalArtifactStore
from dnoscanner.infrastructure.persistence.memory import InMemoryState, InMemoryUnitOfWork
from dnoscanner.infrastructure.secrets.memory import InMemorySecretVault
from dnoscanner.ports.execution import ExecutionContext


class FixedClock:
    def __init__(self, now: datetime) -> None:
        self.value = now

    def now(self) -> datetime:
        return self.value


@pytest.mark.asyncio
async def test_browser_surface_creates_scoped_templates_and_is_idempotent(
    scope: Scope,
    now: datetime,
    tmp_path: Path,
) -> None:
    state = InMemoryState()
    workspace_id = uuid4()
    engagement = (
        Engagement.create(workspace_id, "shop", scope, created_at=now)
        .with_goals((Goal.create("Coverage", "Fresh evidence"),), now)
        .mark_ready(now)
        .start(now)
    )
    async with InMemoryUnitOfWork(state) as uow:
        await uow.engagements.add(engagement.workspace_id, engagement)
        await uow.commit()
    clock = FixedClock(now)
    artifacts = LocalArtifactStore(tmp_path)
    evidence = EvidenceService(lambda: InMemoryUnitOfWork(state), artifacts, clock)
    service = BrowserSurfaceService(
        lambda: InMemoryUnitOfWork(state),
        InMemorySecretVault(),
        evidence,
        clock,
    )
    action = Action.create(
        engagement.id,
        uuid4(),
        ActionSpec.create("browser.capture", scope.origins[0].key, {"path": "/", "role": "anonymous"}),
        created_at=now,
    )
    capture = BrowserCapture(
        screenshot=b"png",
        dom=b"html",
        final_url=scope.origins[0].key,
        title="Shop",
        status_code=200,
        request_count=1,
        links=(f"{scope.origins[0].key}/account?tab=1", "https://outside.example/ignored"),
        forms=(
            BrowserForm(
                action=f"{scope.origins[0].key}/login",
                method="POST",
                fields=("email", "password"),
            ),
        ),
    )
    context = ExecutionContext(workspace_id=engagement.workspace_id, correlation_id=uuid4(), scope=scope)
    asset_id = AssetId(uuid4())

    result = await service.capture(context, action, capture, EvidenceId(uuid4()), asset_id)
    repeated = await service.capture(context, action, capture, EvidenceId(uuid4()), asset_id)

    assert result.templates == 2
    assert result.out_of_scope == 1
    assert repeated.templates == 0
    async with InMemoryUnitOfWork(state) as uow:
        templates = await uow.request_templates.list(engagement.workspace_id, engagement.id)
        coverage = await uow.coverage.list(engagement.workspace_id, engagement.id)
        await uow.commit()
    assert {(item.method, item.path) for item in templates} == {("GET", "/account"), ("POST", "/login")}
    login = next(item for item in templates if item.path == "/login")
    assert login.side_effecting
    assert login.body is not None
    assert len(coverage) == 2

    user_action = Action.create(
        engagement.id,
        uuid4(),
        ActionSpec.create("browser.capture", scope.origins[0].key, {"path": "/", "role": "user_a"}),
        created_at=now,
    )
    user_result = await service.capture(context, user_action, capture, EvidenceId(uuid4()), asset_id)

    assert user_result.templates == 1
    async with InMemoryUnitOfWork(state) as uow:
        templates = await uow.request_templates.list(engagement.workspace_id, engagement.id)
        coverage = await uow.coverage.list(engagement.workspace_id, engagement.id)
        await uow.commit()
    user_login = next(item for item in templates if item.path == "/login" and item.source_role == "user_a")
    assert user_login.body is not None
    assert user_login.body.artifact.sha256 == login.body.artifact.sha256
    assert user_login.body.artifact.id != login.body.artifact.id
    assert len(coverage) == 3
