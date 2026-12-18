from __future__ import annotations

from collections.abc import Callable
from uuid import UUID

from dnoscanner.application.unit_of_work import UnitOfWork
from dnoscanner.contracts.events import EventEnvelope
from dnoscanner.domain.finding import EvidenceUse, Finding
from dnoscanner.domain.ids import WorkspaceId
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
        now = self._clock.now()
        async with self._uow_factory() as uow:
            existing = await uow.findings.list(workspace_id, finding.engagement_id)
            for candidate in existing:
                if candidate.root_cause_fingerprint == finding.root_cause_fingerprint:
                    return candidate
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
            await uow.commit()
        return finding
