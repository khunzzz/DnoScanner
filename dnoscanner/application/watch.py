from __future__ import annotations

from collections.abc import Callable

from dnoscanner.application.errors import AggregateNotFound
from dnoscanner.application.unit_of_work import UnitOfWork
from dnoscanner.contracts.events import EventEnvelope
from dnoscanner.contracts.watch import (
    ApprovalView,
    BudgetView,
    TrafficView,
    WatchEvent,
    WatchSnapshot,
)
from dnoscanner.domain.coverage import CoverageState
from dnoscanner.domain.execution import IntentState
from dnoscanner.domain.ids import EngagementId, WorkspaceId
from dnoscanner.domain.ledger import ExecutionState
from dnoscanner.ports.repositories import EventRecord

WATCH_DETAIL_FIELDS = {
    "abuse_cases",
    "accepted_intents",
    "action_id",
    "action_kind",
    "target",
    "cache_read_tokens",
    "cache_write_tokens",
    "candidate_findings",
    "capabilities",
    "capture",
    "completion",
    "console_count",
    "duplicates",
    "duration_ms",
    "endpoints",
    "evidence_count",
    "exit_code",
    "failure_kind",
    "failure_reason",
    "finding_id",
    "input_tokens",
    "intent_count",
    "links",
    "forms",
    "model_id",
    "network_count",
    "network_denied",
    "normalized_count",
    "observation_id",
    "observations",
    "output_count",
    "output_tokens",
    "out_of_scope",
    "page_error_count",
    "planner_failure",
    "proposal_findings",
    "proposal_hypotheses",
    "proposal_intents",
    "proven_goal_ids",
    "reason",
    "registration",
    "replay_mode",
    "requests",
    "request_count",
    "research_tasks",
    "sandbox",
    "state",
    "status",
    "status_code",
    "tool",
    "tool_version",
    "templates",
    "trace",
    "unknowns",
}


class WatchService:
    def __init__(self, uow_factory: Callable[[], UnitOfWork]) -> None:
        self._uow_factory = uow_factory

    async def poll(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        *,
        after: int = 0,
        limit: int = 200,
    ) -> WatchSnapshot:
        async with self._uow_factory() as uow:
            engagement = await uow.engagements.get(workspace_id, engagement_id)
            if engagement is None:
                raise AggregateNotFound("engagement", engagement_id)
            records = await uow.events.read(workspace_id, engagement_id, after=after, limit=limit)
            intents = await uow.intents.list(workspace_id, engagement_id)
            executions = await uow.executions.list(workspace_id, engagement_id)
            findings = await uow.findings.list(workspace_id, engagement_id)
            budgets = await uow.budgets.list(workspace_id, engagement_id)
            coverage = await uow.coverage.list(workspace_id, engagement_id)
            await uow.commit()
        events = tuple(self._event(record) for record in records)
        traffic = tuple(view for record in records if (view := self._traffic(record)) is not None)
        return WatchSnapshot(
            workspace_id=workspace_id,
            engagement_id=engagement_id,
            engagement_name=engagement.name,
            state=engagement.state,
            version=engagement.version,
            cursor=records[-1].sequence if records else after,
            events=events,
            traffic=traffic,
            pending_approvals=tuple(
                ApprovalView(action_id=item.action_id, execution_id=item.id, updated_at=item.updated_at)
                for item in executions
                if item.state == ExecutionState.INTENDED
            ),
            budgets=tuple(
                BudgetView(budget_id=item.id, limits=item.limits, reserved=item.reserved, settled=item.settled)
                for item in budgets
            ),
            active_intents=sum(
                item.state
                in {
                    IntentState.ACCEPTED,
                    IntentState.LEASED,
                    IntentState.DISPATCHED,
                }
                for item in intents
            ),
            findings=len(findings),
            coverage_gaps=sum(item.state in {CoverageState.UNEXPLORED, CoverageState.BLOCKED} for item in coverage),
        )

    @staticmethod
    def _event(record: EventRecord) -> WatchEvent:
        event = record.event
        return WatchEvent(
            sequence=record.sequence,
            event_id=event.event_id,
            event_type=event.event_type,
            occurred_at=event.occurred_at,
            actor=event.actor,
            summary=WatchService._summary(event),
            details={key: event.payload[key] for key in sorted(WATCH_DETAIL_FIELDS) if key in event.payload},
        )

    @staticmethod
    def _traffic(record: EventRecord) -> TrafficView | None:
        event = record.event
        if event.event_type != "traffic.recorded":
            return None
        payload = event.payload
        return TrafficView(
            sequence=record.sequence,
            exchange_id=payload["exchange_id"],
            occurred_at=event.occurred_at,
            method=str(payload["method"]),
            origin=str(payload["origin"]),
            path=str(payload["path"]),
            status_code=payload["status_code"],
            role=str(payload["role"]),
            duration_ms=payload["duration_ms"],
        )

    @staticmethod
    def _summary(event: EventEnvelope) -> str:
        payload = event.payload
        if event.event_type == "traffic.recorded":
            status = payload.get("status_code") or "-"
            return f"{payload.get('method', '?')} {payload.get('path', '/')} {status} role={payload.get('role', '?')}"
        if event.event_type == "brief.updated":
            return (
                f"Analysis updated ({payload.get('model_id', 'model')}): research={payload.get('research_tasks', 0)} "
                f"abuse_cases={payload.get('abuse_cases', 0)} unknowns={payload.get('unknowns', 0)}"
            )
        if event.event_type == "brief.failed":
            return (
                f"Analysis failed ({payload.get('failure_kind', 'error')}): {payload.get('reason') or 'unknown error'}"
            )
        if event.event_type.startswith("engagement."):
            return str(payload.get("state") or payload.get("name") or event.aggregate_id)
        if event.event_type.startswith("planning."):
            base = (
                f"completion={payload.get('completion', 'unknown')} "
                f"accepted={payload.get('accepted_intents', 0)} duplicates={payload.get('duplicates', 0)}"
            )
            if payload.get("planner_failure"):
                return (
                    f"{base} planner_failure={payload['planner_failure']} reason={payload.get('failure_reason') or '-'}"
                )
            return base
        if event.event_type in {"action.succeeded", "action.failed", "action.unknown_outcome"}:
            kind = payload.get("action_kind") or "action"
            state = payload.get("state") or event.event_type.rsplit(".", 1)[-1]
            target = payload.get("target")
            reason = f" reason={payload['reason']}" if payload.get("reason") else ""
            return f"{kind} {state} target={target}{reason}" if target else f"{kind} {state}{reason}"
        if event.event_type == "intent.completed":
            kind = payload.get("action_kind") or "intent"
            target = payload.get("target")
            reason = (
                f" reason={payload['reason']}"
                if payload.get("reason") and payload.get("reason") != payload.get("state")
                else ""
            )
            base = f"{kind} {payload.get('state', 'completed')}"
            return f"{base} target={target}{reason}" if target else f"{base}{reason}"
        if event.event_type.startswith("execution."):
            return str(payload.get("state") or payload.get("reason") or event.aggregate_id)
        return f"{event.aggregate_type} {event.aggregate_id}"
