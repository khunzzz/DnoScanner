from __future__ import annotations

from collections.abc import Callable
from uuid import UUID

from dnoscanner.application.errors import AggregateNotFound
from dnoscanner.application.unit_of_work import UnitOfWork
from dnoscanner.contracts.events import EventEnvelope
from dnoscanner.domain.finding import EvidenceUse, Finding
from dnoscanner.domain.ids import EngagementId, FindingId, WorkspaceId
from dnoscanner.ports.clock import Clock


class FindingService:
    def __init__(self, uow_factory: Callable[[], UnitOfWork], clock: Clock) -> None:
        self._uow_factory = uow_factory
        self._clock = clock

    async def submit(
        self,
        workspace_id: WorkspaceId,
        finding: Finding,
        evidence: tuple[EvidenceUse, ...],
        *,
        actor: str,
        correlation_id: UUID,
    ) -> Finding:
        async with self._uow_factory() as uow:
            finding, _ = await self.submit_in_transaction(
                uow,
                workspace_id,
                finding,
                evidence,
                actor=actor,
                correlation_id=correlation_id,
            )
            await uow.commit()
        return finding

    async def submit_in_transaction(
        self,
        uow: UnitOfWork,
        workspace_id: WorkspaceId,
        finding: Finding,
        evidence: tuple[EvidenceUse, ...],
        *,
        actor: str,
        correlation_id: UUID,
    ) -> tuple[Finding, bool]:
        now = self._clock.now()
        engagement = await uow.engagements.get(workspace_id, finding.engagement_id)
        if engagement is None:
            raise AggregateNotFound("engagement", finding.engagement_id)
        known_goals = {goal.id for goal in engagement.goals}
        if not set(finding.goal_ids).issubset(known_goals):
            raise ValueError("Finding references an unknown engagement goal")
        existing = await uow.findings.list(workspace_id, finding.engagement_id)
        for candidate in existing:
            if candidate.root_cause_fingerprint == finding.root_cause_fingerprint:
                return candidate, False
        finding = finding.submit(evidence, now)
        await uow.findings.add(workspace_id, finding)
        await uow.events.append(
            workspace_id,
            EventEnvelope.create(
                event_type="finding.candidate_created",
                schema_version=1,
                occurred_at=now,
                workspace_id=workspace_id,
                engagement_id=finding.engagement_id,
                aggregate_type="finding",
                aggregate_id=finding.id,
                aggregate_version=finding.version,
                actor=actor,
                correlation_id=correlation_id,
                payload={"evidence_count": len(evidence)},
            ),
        )
        return finding, True

    async def get(self, workspace_id: WorkspaceId, finding_id: FindingId) -> Finding:
        async with self._uow_factory() as uow:
            finding = await uow.findings.get(workspace_id, finding_id)
            await uow.commit()
        if finding is None:
            raise AggregateNotFound("finding", finding_id)
        return finding

    async def list(self, workspace_id: WorkspaceId, engagement_id: EngagementId) -> tuple[Finding, ...]:
        async with self._uow_factory() as uow:
            findings = await uow.findings.list(workspace_id, engagement_id)
            await uow.commit()
        return findings
