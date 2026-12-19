from __future__ import annotations

from datetime import datetime
from uuid import uuid4

import pytest

from dnoscanner.application.context import ContextCompiler
from dnoscanner.application.target_profile import TargetProfileService
from dnoscanner.domain.engagement import Engagement, Goal, Scope, Workspace
from dnoscanner.domain.planning import PlanningState
from dnoscanner.infrastructure.persistence.memory import InMemoryState, InMemoryUnitOfWork

from .test_action_catalog import make_template


class FixedClock:
    def __init__(self, now: datetime) -> None:
        self.value = now

    def now(self) -> datetime:
        return self.value


@pytest.mark.asyncio
async def test_target_profile_is_compact_deterministic_and_versioned(scope: Scope, now: datetime) -> None:
    state = InMemoryState()
    workspace = Workspace.create("client")
    engagement = (
        Engagement.create(workspace.id, "shop", scope, created_at=now)
        .with_goals((Goal.create("Access control", "Fresh proof"),), now)
        .mark_ready(now)
        .start(now)
    )
    template = make_template(scope, engagement.id, now)
    async with InMemoryUnitOfWork(state) as uow:
        await uow.workspaces.add(workspace.id, workspace)
        await uow.engagements.add(workspace.id, engagement)
        await uow.request_templates.add(workspace.id, template)
        await uow.commit()
    service = TargetProfileService(
        lambda: InMemoryUnitOfWork(state),
        FixedClock(now),
        ("http.request", "protocol.http2"),
    )

    first = await service.refresh(workspace.id, engagement.id, correlation_id=uuid4())
    repeated = await service.refresh(workspace.id, engagement.id, correlation_id=uuid4())

    assert first.changed is True
    assert repeated.changed is False
    assert first.profile.origins == (scope.origins[0].key,)
    assert first.profile.roles == ("user_a",)
    assert first.profile.protocols == ("http1", "http2")
    assert first.profile.endpoint_count == 1
    assert repeated.profile.version == 1

    second_template = template.model_copy(update={"id": uuid4(), "path": "/orders/2"})
    async with InMemoryUnitOfWork(state) as uow:
        await uow.request_templates.add(workspace.id, second_template)
        await uow.commit()
    updated = await service.refresh(workspace.id, engagement.id, correlation_id=uuid4())

    assert updated.changed is True
    assert updated.profile.version == 2
    assert updated.profile.endpoint_count == 2

    async with InMemoryUnitOfWork(state) as uow:
        compiled = await ContextCompiler(None).compile(
            uow,
            engagement,
            PlanningState.create(engagement.id, created_at=now),
            coverage=(),
            hypotheses=(),
            intents=(),
            graphs=(),
            budget=None,
            negative_history=(),
            pivot_reasons=(),
        )
        await uow.commit()
    assert compiled.context.target_profile == updated.profile
    assert '"endpoint_count":2' in compiled.context.render_prompt()
