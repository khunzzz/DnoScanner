from __future__ import annotations

from datetime import datetime
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from dnoscanner.application.evidence import EvidenceService
from dnoscanner.application.oob import OOBService
from dnoscanner.domain.engagement import Engagement, Goal, Scope
from dnoscanner.domain.ids import new_id
from dnoscanner.domain.oob import OOBKind, OOBStatus
from dnoscanner.infrastructure.artifacts.local import LocalArtifactStore
from dnoscanner.infrastructure.oob import create_oob_app
from dnoscanner.infrastructure.persistence.memory import InMemoryState, InMemoryUnitOfWork


class FixedClock:
    def __init__(self, now: datetime) -> None:
        self.now_value = now

    def now(self) -> datetime:
        return self.now_value


@pytest.mark.asyncio
async def test_oob_http_callback_is_durable_sensitive_and_idempotent(
    scope: Scope, now: datetime, tmp_path: Path
) -> None:
    state = InMemoryState()
    engagement = (
        Engagement.create(new_id(), "shop", scope, created_at=now)
        .with_goals((Goal.create("OOB", "Callback evidence"),), now)
        .mark_ready(now)
        .start(now)
    )
    async with InMemoryUnitOfWork(state) as uow:
        await uow.engagements.add(engagement.workspace_id, engagement)
        await uow.commit()
    evidence = EvidenceService(lambda: InMemoryUnitOfWork(state), LocalArtifactStore(tmp_path), FixedClock(now))
    service = OOBService(lambda: InMemoryUnitOfWork(state), evidence, FixedClock(now))
    interaction = await service.register(
        engagement.workspace_id,
        engagement.id,
        OOBKind.HTTP,
        actor="agent",
        correlation_id=uuid4(),
    )
    app = create_oob_app(service)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://oob.test") as client:
        first = await client.post(f"/v1/oob/{engagement.workspace_id}/{interaction.id}", content=b"raw-oob-secret")
        second = await client.post(f"/v1/oob/{engagement.workspace_id}/{interaction.id}", content=b"raw-oob-secret")
        with pytest.raises(ValueError, match="1000000"):
            await client.post(
                f"/v1/oob/{engagement.workspace_id}/{interaction.id}",
                content=b"x" * 1_000_001,
            )

    assert first.status_code == 200 and second.status_code == 200
    completed = await service.get(engagement.workspace_id, interaction.id)
    assert completed.status is OOBStatus.RECEIVED
    assert completed.evidence_id is not None
    assert completed.scope_version == engagement.scope.version
    assert all(b"raw-oob-secret" not in event.to_canonical_bytes() for event in state.events)
    assert len([item for item in state.records["oob_interaction"].values()]) == 1
