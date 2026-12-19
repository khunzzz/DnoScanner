from __future__ import annotations

import pytest

from dnoscanner.application.remote import RemoteControlService, RemoteWatchService
from dnoscanner.contracts.watch import WatchSnapshot
from dnoscanner.contracts.workflows import AutonomousControl
from dnoscanner.domain.ids import new_id
from dnoscanner.domain.security import AuthorizationError, Principal, Role, WorkspaceGrant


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

    async def control(self, workspace_id, engagement_id, operation: AutonomousControl) -> str:
        self.calls += 1
        return operation.value


@pytest.mark.asyncio
async def test_remote_services_authorize_before_io() -> None:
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
    watch = FakeWatch(snapshot)
    control = FakeControl()
    principal = Principal("operator", (WorkspaceGrant(workspace_id, (Role.OPERATOR,)),))

    watched = await RemoteWatchService(watch).poll(principal, workspace_id, engagement_id)
    result = await RemoteControlService(control).control(
        principal, workspace_id, engagement_id, AutonomousControl.PAUSE
    )

    assert watched == snapshot and result == "pause"
    assert watch.calls == 1 and control.calls == 1
    revoked = Principal("revoked", principal.grants, revoked=True)
    with pytest.raises(AuthorizationError):
        await RemoteWatchService(watch).poll(revoked, workspace_id, engagement_id)
    with pytest.raises(AuthorizationError):
        await RemoteControlService(control).control(revoked, workspace_id, engagement_id, AutonomousControl.ABORT)
    assert watch.calls == 1 and control.calls == 1
