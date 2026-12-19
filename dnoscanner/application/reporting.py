from __future__ import annotations

import html
import io
import zipfile
from collections.abc import Callable
from datetime import datetime

from dnoscanner.application.errors import AggregateNotFound
from dnoscanner.application.har_export import build_har
from dnoscanner.application.sarif import build_sarif
from dnoscanner.application.unit_of_work import UnitOfWork
from dnoscanner.contracts.reporting import (
    EngagementReport,
    EvidenceManifestEntry,
    EvidencePackageManifest,
    ReportFormat,
)
from dnoscanner.domain.common import canonical_json
from dnoscanner.domain.coverage import CoverageRecord, CoverageState, WebCoverageCell
from dnoscanner.domain.evidence import Evidence
from dnoscanner.domain.ids import EngagementId, FindingId, WorkspaceId
from dnoscanner.ports.artifacts import ArtifactStore
from dnoscanner.ports.clock import Clock


class ReportingService:
    def __init__(
        self,
        uow_factory: Callable[[], UnitOfWork],
        artifacts: ArtifactStore,
        clock: Clock,
    ) -> None:
        self._uow_factory = uow_factory
        self._artifacts = artifacts
        self._clock = clock

    async def build(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        *,
        finding_id: FindingId | None = None,
    ) -> EngagementReport:
        async with self._uow_factory() as uow:
            engagement = await uow.engagements.get(workspace_id, engagement_id)
            if engagement is None:
                raise AggregateNotFound("engagement", engagement_id)
            findings = await uow.findings.list(workspace_id, engagement_id)
            if finding_id is not None:
                findings = tuple(item for item in findings if item.id == finding_id)
                if not findings:
                    raise AggregateNotFound("finding", finding_id)
            coverage = await uow.coverage.list(workspace_id, engagement_id)
            briefs = await uow.briefs.list(workspace_id, engagement_id)
            await uow.commit()
        latest = max(briefs, key=lambda item: item.updated_at) if briefs else None
        return EngagementReport(
            engagement_id=engagement_id,
            engagement_name=engagement.name,
            generated_at=self._clock.now(),
            findings=tuple(sorted(findings, key=lambda item: str(item.id))),
            coverage_gaps=tuple(
                self._coverage_gap(record)
                for record in coverage
                if record.state in {CoverageState.UNEXPLORED, CoverageState.BLOCKED}
            ),
            unknowns=tuple(item.question for item in latest.unknowns) if latest is not None else (),
        )

    async def export(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        formats: tuple[str, ...],
        *,
        finding_id: FindingId | None = None,
    ) -> dict[str, bytes]:
        report = await self.build(workspace_id, engagement_id, finding_id=finding_id)
        result = {}
        for value in formats:
            format_name = ReportFormat(value)
            match format_name:
                case ReportFormat.JSON:
                    result[format_name.value] = canonical_json(report.model_dump(mode="json")).encode("utf-8")
                case ReportFormat.MD:
                    result[format_name.value] = self.markdown(report).encode("utf-8")
                case ReportFormat.HTML:
                    result[format_name.value] = self.html(report).encode("utf-8")
                case ReportFormat.ZIP:
                    result[format_name.value] = await self.package(report, workspace_id)
                case ReportFormat.SARIF:
                    result[format_name.value] = canonical_json(build_sarif(report)).encode("utf-8")
                case ReportFormat.HAR:
                    result[format_name.value] = await self._har(workspace_id, engagement_id)
                case _:
                    raise ValueError(f"Unsupported report format: {format_name}")
        return result

    async def _har(self, workspace_id: WorkspaceId, engagement_id: EngagementId) -> bytes:
        async with self._uow_factory() as uow:
            exchanges = await uow.traffic.list(workspace_id, engagement_id)
            evidence_ids = tuple(dict.fromkeys(item for exchange in exchanges for item in exchange.evidence_ids))
            evidence_items = await uow.evidence.get_many(workspace_id, evidence_ids)
            await uow.commit()
        evidence = {item.id: item for item in evidence_items}
        missing = next((item for item in evidence_ids if item not in evidence), None)
        if missing is not None:
            raise AggregateNotFound("evidence", missing)
        payloads = {item.id: await self._artifacts.get(item.artifact) for item in evidence_items}
        return canonical_json(build_har(exchanges, evidence, payloads)).encode("utf-8")

    async def package(self, report: EngagementReport, workspace_id: WorkspaceId) -> bytes:
        async with self._uow_factory() as uow:
            evidence_ids = tuple(
                dict.fromkeys(use.evidence_id for finding in report.findings for use in finding.evidence)
            )
            evidence_records = await uow.evidence.get_many(workspace_id, evidence_ids)
            evidence_by_id = {item.id: item for item in evidence_records}
            for evidence_id in evidence_ids:
                if evidence_id not in evidence_by_id:
                    raise AggregateNotFound("evidence", evidence_id)
            await uow.commit()
        entries = tuple(
            self._manifest_entry(evidence)
            for _, evidence in sorted(evidence_by_id.items(), key=lambda item: str(item[0]))
        )
        manifest = EvidencePackageManifest(
            engagement_id=report.engagement_id,
            generated_at=report.generated_at,
            finding_ids=tuple(item.id for item in report.findings),
            artifacts=entries,
        )
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            self._write(
                archive, "report.json", canonical_json(report.model_dump(mode="json")).encode(), report.generated_at
            )
            self._write(
                archive, "manifest.json", canonical_json(manifest.model_dump(mode="json")).encode(), report.generated_at
            )
            for entry in entries:
                evidence = evidence_by_id[entry.evidence_id]
                payload = await self._artifacts.get(evidence.artifact)
                self._write(archive, entry.path, payload, report.generated_at)
        return buffer.getvalue()

    def markdown(self, report: EngagementReport) -> str:
        lines = [
            f"# Engagement: {report.engagement_name}",
            "",
            f"Generated: {report.generated_at.isoformat()}",
            "",
            f"Findings: {len(report.findings)}",
            "",
        ]
        for finding in report.findings:
            lines.extend(
                [
                    f"## {finding.title}",
                    "",
                    f"- ID: `{finding.id}`",
                    f"- Verification: **{finding.verification.value}**",
                    f"- Handling: **{finding.handling.value}**",
                    f"- CVSS: {finding.cvss_version or 'not_assessed'} {finding.cvss_vector or 'not_assessed'}",
                    f"- Score: {finding.cvss_score if finding.cvss_score is not None else 'not_assessed'}",
                    f"- Severity: {finding.cvss_severity or 'not_assessed'}",
                    f"- Business risk: {finding.business_risk}",
                    "",
                    finding.summary,
                    "",
                    "### Impact",
                    "",
                    f"Demonstrated: {finding.demonstrated_impact or 'not_assessed'}",
                    "",
                    f"Potential: {finding.potential_impact or 'not_assessed'}",
                    "",
                    "### Reproduction",
                    "",
                ]
            )
            lines.extend(f"{index}. {step}" for index, step in enumerate(finding.reproduction_steps, start=1))
            if not finding.reproduction_steps:
                lines.append("not_assessed")
            lines.extend(["", "### Remediation", "", finding.remediation, "", "### Evidence", ""])
            lines.extend(f"- `{item.evidence_id}` ({item.role.value})" for item in finding.evidence)
            lines.extend(["", "Verification notes:", ""])
            lines.extend(f"- {note}" for note in finding.verification_notes)
            lines.append("")
        lines.extend(["## Coverage gaps", ""])
        lines.extend(f"- {gap}" for gap in report.coverage_gaps)
        lines.extend(["", "## Unknowns", ""])
        lines.extend(f"- {unknown}" for unknown in report.unknowns)
        return "\n".join(lines) + "\n"

    def html(self, report: EngagementReport) -> str:
        sections = []
        for finding in report.findings:
            evidence = "".join(
                f"<li><code>{html.escape(str(item.evidence_id))}</code> {html.escape(item.role.value)}</li>"
                for item in finding.evidence
            )
            sections.append(
                "<article>"
                f"<h2>{html.escape(finding.title)}</h2>"
                f"<p>Verification: <strong>{html.escape(finding.verification.value)}</strong></p>"
                f"<p>CVSS: {html.escape(finding.cvss_vector or 'not_assessed')}; "
                f"Score: {html.escape(str(finding.cvss_score))}; Severity: {html.escape(finding.cvss_severity or 'not_assessed')}</p>"
                f"<p>{html.escape(finding.summary)}</p>"
                f"<p>Demonstrated impact: {html.escape(finding.demonstrated_impact or 'not_assessed')}</p>"
                f"<p>Potential impact: {html.escape(finding.potential_impact or 'not_assessed')}</p>"
                f"<p>Remediation: {html.escape(finding.remediation)}</p>"
                f"<ul>{evidence}</ul>"
                "</article>"
            )
        gaps = "".join(f"<li>{html.escape(item)}</li>" for item in report.coverage_gaps)
        unknowns = "".join(f"<li>{html.escape(item)}</li>" for item in report.unknowns)
        return (
            '<!doctype html><html><head><meta charset="utf-8">'
            f"<title>{html.escape(report.engagement_name)}</title></head><body>"
            f"<h1>{html.escape(report.engagement_name)}</h1>"
            + "".join(sections)
            + f"<h2>Coverage gaps</h2><ul>{gaps}</ul><h2>Unknowns</h2><ul>{unknowns}</ul></body></html>"
        )

    @staticmethod
    def _manifest_entry(evidence: Evidence) -> EvidenceManifestEntry:
        artifact = evidence.artifact
        return EvidenceManifestEntry(
            evidence_id=evidence.id,
            artifact_id=artifact.id,
            path=f"evidence/{artifact.id}",
            sha256=artifact.sha256,
            size=artifact.size,
            media_type=artifact.media_type,
            role=evidence.role,
            source=evidence.source,
            source_action_id=str(artifact.source_action_id) if artifact.source_action_id else None,
            target_build=evidence.target_build,
            session_version=evidence.session_version,
            redaction_of=evidence.redaction_of,
            quote=evidence.quote,
        )

    @staticmethod
    def _write(archive: zipfile.ZipFile, name: str, payload: bytes, now: datetime) -> None:
        info = zipfile.ZipInfo(name, date_time=(now.year, now.month, now.day, now.hour, now.minute, now.second))
        info.compress_type = zipfile.ZIP_DEFLATED
        archive.writestr(info, payload)

    @staticmethod
    def _coverage_gap(record: CoverageRecord) -> str:
        cell = record.cell
        if isinstance(cell, WebCoverageCell):
            return f"{cell.asset_id}:{cell.endpoint}:{cell.method}:{cell.role}:{cell.risk_area}"
        return f"{cell.workflow}:{cell.transition}:{cell.role}:{cell.invariant}"
