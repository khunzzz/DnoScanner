from __future__ import annotations

from collections.abc import Callable
from uuid import UUID

from cvss import CVSS3, CVSS4  # type: ignore[import-untyped]

from dnoscanner.application.errors import AggregateNotFound
from dnoscanner.application.unit_of_work import UnitOfWork
from dnoscanner.contracts.events import EventEnvelope
from dnoscanner.domain.finding import Finding
from dnoscanner.domain.ids import FindingId, WorkspaceId
from dnoscanner.ports.clock import Clock


class SeverityService:
    def __init__(self, uow_factory: Callable[[], UnitOfWork], clock: Clock) -> None:
        self._uow_factory = uow_factory
        self._clock = clock

    async def set_cvss(
        self,
        workspace_id: WorkspaceId,
        finding_id: FindingId,
        vector: str,
        *,
        rationale: str,
        business_risk: str,
        actor: str,
        correlation_id: UUID,
    ) -> Finding:
        if vector.startswith("CVSS:3.1/"):
            model = CVSS3(vector)
            version = "3.1"
        elif vector.startswith("CVSS:4.0/"):
            model = CVSS4(vector)
            version = "4.0"
        else:
            raise ValueError("CVSS vector must use version 3.1 or 4.0")
        score = model.scores()[0]
        severity = model.severities()[0]
        canonical_vector = model.clean_vector()
        now = self._clock.now()
        async with self._uow_factory() as uow:
            finding = await uow.findings.get(workspace_id, finding_id)
            if finding is None:
                raise AggregateNotFound("finding", finding_id)
            updated = finding.set_severity(
                version,
                canonical_vector,
                score,
                severity,
                rationale,
                business_risk,
                now,
            )
            await uow.findings.save(workspace_id, updated, finding.version)
            await uow.events.append(
                workspace_id,
                EventEnvelope.create(
                    event_type="finding.severity_set",
                    schema_version=1,
                    occurred_at=now,
                    workspace_id=workspace_id,
                    engagement_id=finding.engagement_id,
                    aggregate_type="finding",
                    aggregate_id=finding.id,
                    aggregate_version=updated.version,
                    actor=actor,
                    correlation_id=correlation_id,
                    payload={
                        "cvss_version": version,
                        "cvss_vector": canonical_vector,
                        "score": score,
                        "severity": severity,
                    },
                ),
            )
            await uow.commit()
        return updated
