from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest

from dnoscanner.application.actions import ActionService
from dnoscanner.application.manual import InterceptService
from dnoscanner.application.replay import ReplayService
from dnoscanner.contracts.manual import RequestEdit
from dnoscanner.contracts.protocols import ProtocolKind
from dnoscanner.contracts.traffic import BodySpec, HeaderSpec, ReplayMode, RequestTemplate, ValueSpec
from dnoscanner.domain.budget import Usage
from dnoscanner.domain.engagement import Engagement, Goal, Scope
from dnoscanner.domain.errors import InvalidTransition
from dnoscanner.domain.ids import EvidenceId, RequestTemplateId, new_id
from dnoscanner.domain.manual import InterceptState
from dnoscanner.infrastructure.artifacts.local import LocalArtifactStore
from dnoscanner.infrastructure.persistence.memory import InMemoryState, InMemoryUnitOfWork


class FixedClock:
    def __init__(self, now: datetime) -> None:
        self.value = now

    def now(self) -> datetime:
        return self.value


async def make_service(scope: Scope, now: datetime, root: Path):
    state = InMemoryState()
    engagement = (
        Engagement.create(new_id(), "shop", scope, created_at=now)
        .with_goals((Goal.create("manual", "Controlled replay"),), now)
        .mark_ready(now)
        .start(now)
    )
    template = RequestTemplate(
        id=RequestTemplateId(new_id()),
        engagement_id=engagement.id,
        origin=scope.origins[0],
        method="GET",
        path="/original",
        headers=(HeaderSpec(name="X-Remove", value=ValueSpec(value="yes")),),
        source_evidence_id=EvidenceId(new_id()),
        source_role="anonymous",
        created_at=now,
    )
    async with InMemoryUnitOfWork(state) as uow:
        await uow.engagements.add(engagement.workspace_id, engagement)
        await uow.request_templates.add(engagement.workspace_id, template)
        await uow.commit()
    clock = FixedClock(now)
    replay = ReplayService(lambda: InMemoryUnitOfWork(state), clock)
    service = InterceptService(lambda: InMemoryUnitOfWork(state), replay, clock)
    budget = await ActionService(lambda: InMemoryUnitOfWork(state), clock).create_budget(
        engagement.workspace_id,
        engagement.id,
        Usage(actions=5, requests=5),
        actor="operator",
        correlation_id=new_id(),
    )
    return state, engagement, template, budget, service


@pytest.mark.asyncio
async def test_intercept_modify_forward_is_atomic_and_idempotent(scope: Scope, now: datetime, tmp_path: Path) -> None:
    state, engagement, original, budget, service = await make_service(scope, now, tmp_path)
    held = await service.hold(
        engagement.workspace_id, engagement.id, original.id, actor="operator", correlation_id=new_id()
    )
    body_artifact = await LocalArtifactStore(tmp_path).put(
        engagement.id, b"raw-body-secret", "text/plain", "manual-edit"
    )
    modified = await service.modify(
        engagement.workspace_id,
        held.id,
        RequestEdit(
            method="POST",
            path="/edited",
            drop_headers=("X-Remove",),
            set_headers=(HeaderSpec(name="X-Reviewed", value=ValueSpec(value="true")),),
            body=BodySpec(artifact=body_artifact, media_type="text/plain"),
        ),
        actor="operator",
        correlation_id=new_id(),
    )

    first = await service.forward(
        engagement.workspace_id,
        held.id,
        budget.id,
        role="anonymous",
        replay_mode=ReplayMode.PROOF,
        protocol=ProtocolKind.HTTP2,
        actor="operator",
        correlation_id=new_id(),
    )
    repeated = await service.forward(
        engagement.workspace_id,
        held.id,
        budget.id,
        role="anonymous",
        replay_mode=ReplayMode.PROOF,
        protocol=ProtocolKind.HTTP2,
        actor="operator",
        correlation_id=new_id(),
    )

    assert modified.state is InterceptState.HELD and modified.current_template_id != original.id
    assert first.input.action.spec.kind == "protocol.http2"
    assert first.input.action.spec.parameters["template_id"] == str(modified.current_template_id)
    assert repeated.duplicate and repeated.input.action.id == first.input.action.id
    assert (await service.get(engagement.workspace_id, held.id)).state is InterceptState.FORWARDED
    assert all(b"raw-body-secret" not in event.to_canonical_bytes() for event in state.events)
    with pytest.raises(InvalidTransition):
        await service.drop(engagement.workspace_id, held.id, actor="operator", correlation_id=new_id())


@pytest.mark.asyncio
async def test_intercept_can_be_dropped_without_creating_replay(scope: Scope, now: datetime, tmp_path: Path) -> None:
    state, engagement, template, _budget, service = await make_service(scope, now, tmp_path)
    held = await service.hold(
        engagement.workspace_id, engagement.id, template.id, actor="operator", correlation_id=new_id()
    )

    dropped = await service.drop(engagement.workspace_id, held.id, actor="operator", correlation_id=new_id())
    repeated = await service.drop(engagement.workspace_id, held.id, actor="operator", correlation_id=new_id())

    assert dropped.state is InterceptState.DROPPED and repeated == dropped
    with pytest.raises(ValueError, match="Dropped"):
        await service.forward(
            engagement.workspace_id,
            held.id,
            new_id(),
            role="anonymous",
            actor="operator",
            correlation_id=new_id(),
        )
    assert state.records["action"] == {}
