from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from textual.widgets import DataTable, Static

from dnoscanner.contracts.watch import TrafficView, WatchEvent, WatchSnapshot
from dnoscanner.contracts.workflows import AutonomousControl
from dnoscanner.domain.ids import EngagementId, WorkspaceId
from dnoscanner.infrastructure.textual.watch import WatchApp


class FakeWatchSource:
    def __init__(self, snapshot: WatchSnapshot) -> None:
        self.snapshot = snapshot
        self.cursors: list[int] = []

    async def poll(self, workspace_id, engagement_id, *, after=0, limit=200) -> WatchSnapshot:
        self.cursors.append(after)
        return self.snapshot


@pytest.mark.asyncio
async def test_textual_watch_renders_snapshot_and_controls() -> None:
    workspace_id = WorkspaceId(uuid4())
    engagement_id = EngagementId(uuid4())
    now = datetime.now(UTC)
    snapshot = WatchSnapshot(
        workspace_id=workspace_id,
        engagement_id=engagement_id,
        engagement_name="shop",
        state="running",
        version=1,
        cursor=1,
        events=(
            WatchEvent(
                sequence=1,
                event_id=uuid4(),
                event_type="traffic.recorded",
                occurred_at=now,
                actor="executor",
                summary="GET /account 200 role=user_a",
            ),
        ),
        traffic=(
            TrafficView(
                sequence=1,
                exchange_id=uuid4(),
                occurred_at=now,
                method="GET",
                origin="https://example.com:443",
                path="/account",
                status_code=200,
                role="user_a",
                duration_ms=12,
            ),
        ),
    )
    source = FakeWatchSource(snapshot)
    operations: list[AutonomousControl] = []

    async def control(operation: AutonomousControl) -> str:
        operations.append(operation)
        return f"{operation} accepted"

    app = WatchApp(source, workspace_id, engagement_id, control=control, interval=60)
    async with app.run_test() as pilot:
        await pilot.pause()
        assert "shop [running]" in str(app.query_one("#summary", Static).content)
        assert app.query_one("#events", DataTable).row_count == 1
        assert app.query_one("#traffic", DataTable).row_count == 1
        await pilot.press("p")
        await pilot.pause()

    assert operations == [AutonomousControl.PAUSE]
    assert source.cursors[0] == 0
