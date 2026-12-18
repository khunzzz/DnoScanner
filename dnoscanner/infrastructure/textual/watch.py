from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import ClassVar, Protocol

from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.widgets import DataTable, Footer, Header, Static

from dnoscanner.contracts.watch import WatchSnapshot
from dnoscanner.contracts.workflows import AutonomousControl
from dnoscanner.domain.ids import EngagementId, WorkspaceId
from dnoscanner.telemetry import redact_text


class WatchSource(Protocol):
    async def poll(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        *,
        after: int = 0,
        limit: int = 200,
    ) -> WatchSnapshot: ...


WatchControl = Callable[[AutonomousControl], Awaitable[str]]


class WatchApp(App[None]):
    TITLE = "DnoScanner watch"
    CSS = """
    #summary { height: 5; padding: 0 1; border: round $accent; }
    #events { height: 1fr; border: round $primary; }
    #traffic { height: 1fr; border: round $primary; }
    #approvals { height: 8; border: round $warning; }
    """
    BINDINGS: ClassVar[list[Binding | tuple[str, str] | tuple[str, str, str]]] = [
        Binding("p", "control('pause')", "Pause"),
        Binding("r", "control('resume')", "Resume"),
        Binding("x", "control('abort')", "Abort"),
        Binding("q", "quit", "Quit"),
    ]

    def __init__(
        self,
        source: WatchSource,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        *,
        control: WatchControl | None = None,
        interval: float = 1.0,
        after: int = 0,
    ) -> None:
        super().__init__()
        if not 0.1 <= interval <= 60:
            raise ValueError("Watch interval must be between 0.1 and 60 seconds")
        self._source = source
        self._workspace_id = workspace_id
        self._engagement_id = engagement_id
        self._control = control
        self._interval = interval
        self._cursor = after
        self._seen: set[object] = set()
        self._poll_lock = asyncio.Lock()

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        yield Static("Loading engagement...", id="summary")
        with Vertical():
            yield DataTable(id="events")
            yield DataTable(id="traffic")
            yield DataTable(id="approvals")
        yield Footer()

    def on_mount(self) -> None:
        events = self.query_one("#events", DataTable)
        events.add_columns("Time", "Event", "Actor", "Summary")
        traffic = self.query_one("#traffic", DataTable)
        traffic.add_columns("Time", "Method", "Origin", "Path", "Status", "Role", "ms")
        approvals = self.query_one("#approvals", DataTable)
        approvals.add_columns("Pending approval", "Execution", "Updated")
        self.set_interval(self._interval, self.poll)
        self.call_later(self.poll)

    async def poll(self) -> None:
        if self._poll_lock.locked():
            return
        async with self._poll_lock:
            try:
                snapshot = await self._source.poll(
                    self._workspace_id,
                    self._engagement_id,
                    after=self._cursor,
                )
                self.apply_snapshot(snapshot)
            except Exception as exc:
                self.notify(redact_text(f"Refresh failed: {exc}"), severity="error")

    def apply_snapshot(self, snapshot: WatchSnapshot) -> None:
        self._cursor = max(self._cursor, snapshot.cursor)
        budget = snapshot.budgets[0] if snapshot.budgets else None
        usage = "no budget"
        if budget is not None:
            used = budget.settled.add(budget.reserved)
            usage = (
                f"actions={used.actions}/{budget.limits.actions} requests={used.requests}/{budget.limits.requests} "
                f"tokens={used.tokens}/{budget.limits.tokens} cost={used.cost_minor}/{budget.limits.cost_minor}"
            )
        self.query_one("#summary", Static).update(
            f"{snapshot.engagement_name} [{snapshot.state.value}] version={snapshot.version}\n"
            f"active intents={snapshot.active_intents} findings={snapshot.findings} "
            f"coverage gaps={snapshot.coverage_gaps}\n{usage}"
        )
        events = self.query_one("#events", DataTable)
        for event in snapshot.events:
            if event.event_id in self._seen:
                continue
            self._seen.add(event.event_id)
            events.add_row(
                event.occurred_at.strftime("%H:%M:%S"),
                event.event_type,
                event.actor,
                event.summary,
                key=str(event.event_id),
            )
        self._trim(events)
        traffic = self.query_one("#traffic", DataTable)
        for exchange in snapshot.traffic:
            traffic.add_row(
                exchange.occurred_at.strftime("%H:%M:%S"),
                exchange.method,
                exchange.origin,
                exchange.path,
                "-" if exchange.status_code is None else str(exchange.status_code),
                exchange.role,
                str(exchange.duration_ms),
                key=f"traffic-{exchange.sequence}",
            )
        self._trim(traffic)
        approvals = self.query_one("#approvals", DataTable)
        approvals.clear()
        for approval in snapshot.pending_approvals:
            approvals.add_row(str(approval.action_id), str(approval.execution_id), approval.updated_at.isoformat())

    async def action_control(self, operation: str) -> None:
        if self._control is None:
            self.notify("Workflow control is unavailable", severity="warning")
            return
        try:
            result = await self._control(AutonomousControl(operation))
            self.notify(redact_text(result))
            await self.poll()
        except Exception as exc:
            self.notify(redact_text(f"Control failed: {exc}"), severity="error")

    @staticmethod
    def _trim(table: DataTable[object]) -> None:
        while table.row_count > 500:
            table.remove_row(next(iter(table.rows)))
