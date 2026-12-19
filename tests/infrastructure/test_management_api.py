from __future__ import annotations

import httpx
import pytest

from dnoscanner.application.remote import RemoteControlService, RemoteWatchService
from dnoscanner.contracts.watch import WatchSnapshot
from dnoscanner.domain.ids import new_id
from dnoscanner.domain.security import AuthenticationError, Principal, Role, WorkspaceGrant
from dnoscanner.infrastructure.management_api import create_management_app


class FakeAuthenticator:
    def __init__(self, principal: Principal) -> None:
        self.principal = principal

    async def authenticate(self, token: str) -> Principal:
        if token != "valid-token":
            raise AuthenticationError("OIDC authentication failed")
        return self.principal


class FakeWatch:
    def __init__(self, snapshot: WatchSnapshot) -> None:
        self.snapshot = snapshot
        self.calls = 0

    async def poll(self, workspace_id, engagement_id, *, after=0, limit=200) -> WatchSnapshot:
        self.calls += 1
        return self.snapshot


class FakeControl:
    def __init__(self) -> None:
        self.calls = 0

    async def control(self, workspace_id, engagement_id, operation) -> str:
        self.calls += 1
        return operation.value


@pytest.mark.asyncio
async def test_management_api_enforces_oidc_and_workspace_rbac() -> None:
    workspace_id = new_id()
    engagement_id = new_id()
    snapshot = WatchSnapshot(
        workspace_id=workspace_id,
        engagement_id=engagement_id,
        engagement_name="shop",
        state="running",
        version=1,
        cursor=0,
    )
    principal = Principal("operator", (WorkspaceGrant(workspace_id, (Role.OPERATOR,)),))
    watch = FakeWatch(snapshot)
    control = FakeControl()
    app = create_management_app(
        FakeAuthenticator(principal),
        RemoteWatchService(watch),
        RemoteControlService(control),
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://management.test") as client:
        denied = await client.get(f"/v1/watch/{workspace_id}/{engagement_id}")
        watched = await client.get(
            f"/v1/watch/{workspace_id}/{engagement_id}",
            headers={"Authorization": "Bearer valid-token"},
        )
        controlled = await client.post(
            f"/v1/control/{workspace_id}/{engagement_id}/pause",
            headers={"Authorization": "Bearer valid-token"},
        )
        other = await client.get(
            f"/v1/watch/{new_id()}/{engagement_id}",
            headers={"Authorization": "Bearer valid-token"},
        )

    assert denied.status_code == 401
    assert watched.status_code == 200
    assert watched.json()["engagement_name"] == "shop"
    assert controlled.status_code == 200 and controlled.json() == {"result": "pause"}
    assert other.status_code == 403
    assert watch.calls == 1 and control.calls == 1


@pytest.mark.asyncio
async def test_management_api_enrolls_and_heartbeats_remote_worker() -> None:
    from dnoscanner.application.remote import RemoteWorkerService
    from dnoscanner.application.workers import WorkerRegistry
    from dnoscanner.domain.engagement import Workspace
    from dnoscanner.infrastructure.persistence.memory import InMemoryState, InMemoryUnitOfWork
    from dnoscanner.ports.clock import SystemClock

    workspace = Workspace.create("client")
    state = InMemoryState()
    async with InMemoryUnitOfWork(state) as uow:
        await uow.workspaces.add(workspace.id, workspace)
        await uow.commit()
    principal = Principal("worker-1", (WorkspaceGrant(workspace.id, (Role.WORKER,)),))
    app = create_management_app(
        FakeAuthenticator(principal),
        RemoteWatchService(
            FakeWatch(
                WatchSnapshot(
                    workspace_id=workspace.id,
                    engagement_id=new_id(),
                    engagement_name="shop",
                    state="running",
                    version=1,
                    cursor=0,
                )
            )
        ),
        RemoteControlService(FakeControl()),
        RemoteWorkerService(WorkerRegistry(lambda: InMemoryUnitOfWork(state), SystemClock())),
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://management.test") as client:
        enrolled = await client.post(
            "/v1/workers/enroll",
            headers={"Authorization": "Bearer valid-token"},
            json={"name": "remote-1", "workspace_ids": [str(workspace.id)], "capabilities": ["browser"]},
        )
        assert enrolled.status_code == 200, enrolled.text
        worker = enrolled.json()
        heartbeat = await client.post(
            f"/v1/workers/{workspace.id}/heartbeat",
            headers={"Authorization": "Bearer valid-token"},
            json={"worker_id": worker["id"], "expected_version": worker["version"]},
        )

    assert heartbeat.status_code == 200, heartbeat.text
    assert heartbeat.json()["version"] == worker["version"] + 1
    assert any(event.actor == "worker-1" for event in state.events)
