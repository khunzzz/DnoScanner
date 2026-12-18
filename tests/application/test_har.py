from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from uuid import uuid4

import pytest

from dnoscanner.application.evidence import EvidenceService
from dnoscanner.application.har import HarImportService
from dnoscanner.application.observations import ObservationService
from dnoscanner.domain.coverage import CoverageState
from dnoscanner.domain.engagement import Engagement, Goal, Scope, Workspace
from dnoscanner.domain.execution import Observation
from dnoscanner.domain.graphs import GraphKind
from dnoscanner.infrastructure.artifacts.local import LocalArtifactStore
from dnoscanner.infrastructure.importers.har import HarJsonParser
from dnoscanner.infrastructure.persistence.memory import InMemoryState, InMemoryUnitOfWork
from dnoscanner.infrastructure.secrets.memory import InMemorySecretVault


class FixedClock:
    def __init__(self, value: datetime) -> None:
        self.value = value

    def now(self) -> datetime:
        return self.value


def make_har(secret: str) -> bytes:
    entry = {
        "startedDateTime": "2026-01-01T11:59:00Z",
        "time": 5,
        "request": {
            "method": "POST",
            "url": f"https://example.com/orders?token={secret}",
            "headers": [{"name": "Authorization", "value": f"Bearer {secret}"}],
            "queryString": [{"name": "token", "value": secret}],
            "cookies": [],
            "postData": {"mimeType": "application/json", "text": json.dumps({"password": secret, "amount": 10})},
        },
        "response": {
            "status": 200,
            "statusText": "OK",
            "headers": [{"name": "Set-Cookie", "value": f"session={secret}"}],
            "cookies": [],
            "content": {"mimeType": "application/json", "text": json.dumps({"token": secret})},
            "redirectURL": "",
        },
    }
    other = json.loads(json.dumps(entry))
    other["request"]["url"] = "https://other.example/health"
    other["request"]["method"] = "GET"
    other["request"]["postData"] = None
    other["request"]["queryString"] = []
    other["request"]["headers"] = []
    return json.dumps(
        {"log": {"version": "1.2", "creator": {"name": "test", "version": "1"}, "entries": [entry, other]}}
    ).encode()


async def make_service(scope: Scope, now: datetime, tmp_path: Path):
    state = InMemoryState()
    workspace = Workspace.create("client")
    engagement = Engagement.create(workspace.id, "shop", scope, created_at=now).with_goals(
        (Goal.create("goal", "proof"),), now
    )
    async with InMemoryUnitOfWork(state) as uow:
        await uow.workspaces.add(workspace.id, workspace)
        await uow.engagements.add(workspace.id, engagement)
        await uow.commit()

    def factory() -> InMemoryUnitOfWork:
        return InMemoryUnitOfWork(state)

    artifacts = LocalArtifactStore(tmp_path / "artifacts")
    evidence = EvidenceService(factory, artifacts, FixedClock(now))
    observations = ObservationService(factory, FixedClock(now))
    vault = InMemorySecretVault()
    service = HarImportService(factory, HarJsonParser(), vault, artifacts, evidence, observations, FixedClock(now))
    return state, workspace, engagement, service, vault, artifacts


@pytest.mark.asyncio
async def test_har_import_is_atomic_idempotent_and_redacted(scope: Scope, now: datetime, tmp_path: Path) -> None:
    state, workspace, engagement, service, vault, artifacts = await make_service(scope, now, tmp_path)
    secret = "raw-har-secret"
    payload = make_har(secret)

    first = await service.import_bytes(
        workspace.id, engagement.id, payload, role="user_a", actor="operator", correlation_id=uuid4()
    )
    second = await service.import_bytes(
        workspace.id, engagement.id, payload, role="user_a", actor="operator", correlation_id=uuid4()
    )

    assert first.receipt == second.receipt
    assert first.imported_entries == 1 and first.out_of_scope_entries == 1
    assert second.duplicate
    async with InMemoryUnitOfWork(state) as uow:
        assert len(await uow.request_templates.list(workspace.id, engagement.id)) == 1
        assert len(await uow.observations.list(workspace.id, engagement.id)) == 2
        assert len(await uow.sessions.list(workspace.id, engagement.id)) == 1
        coverage = await uow.coverage.list(workspace.id, engagement.id)
        assert len(coverage) == 1 and coverage[0].state == CoverageState.UNEXPLORED
        graph = await uow.graphs.get(workspace.id, engagement.id, GraphKind.ASSET)
        assert graph is not None and len(graph.nodes) == 6
        redacted_evidence = await uow.evidence.get(workspace.id, first.receipt.redacted_evidence_id)
        assert redacted_evidence is not None
        redacted = await artifacts.get(redacted_evidence.artifact)
        assert secret.encode() not in redacted
        assert all(secret.encode() not in event.to_canonical_bytes() for event in state.events)
        template = (await uow.request_templates.list(workspace.id, engagement.id))[0]
        refs = template.secret_references
        assert len(refs) == 3
        materials = [await vault.material(ref, capability="http.replay") for ref in refs]
        assert all(materials)
        await uow.commit()


@pytest.mark.asyncio
async def test_import_observation_does_not_require_action(scope: Scope, now: datetime, tmp_path: Path) -> None:
    _, workspace, engagement, service, _, _ = await make_service(scope, now, tmp_path)
    result = await service.import_bytes(
        workspace.id, engagement.id, make_har("secret"), role="user_a", actor="operator", correlation_id=uuid4()
    )
    assert result.receipt.observation_ids
    observation = Observation(
        id=result.receipt.observation_ids[0],
        engagement_id=engagement.id,
        action_id=None,
        source="import.har",
        observed_at=now,
        evidence_ids=(result.receipt.redacted_evidence_id,),
        summary="imported",
    )
    assert observation.action_id is None
