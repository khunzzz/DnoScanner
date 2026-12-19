from __future__ import annotations

import io
import json
import struct
import zipfile
from datetime import datetime
from pathlib import Path
from uuid import uuid4

import pytest
from click.testing import CliRunner

from dnoscanner.application.evidence import EvidenceService
from dnoscanner.application.offline import verify_evidence_package
from dnoscanner.application.reporting import ReportingService
from dnoscanner.application.severity import SeverityService
from dnoscanner.cli import cli
from dnoscanner.domain.engagement import Engagement, Goal, Scope
from dnoscanner.domain.evidence import EvidenceQuote, EvidenceRole
from dnoscanner.domain.finding import EvidenceUse, Finding
from dnoscanner.domain.ids import ActionId, AssetId, new_id
from dnoscanner.infrastructure.artifacts.local import LocalArtifactStore
from dnoscanner.infrastructure.persistence.memory import InMemoryState, InMemoryUnitOfWork


class FixedClock:
    def __init__(self, now: datetime) -> None:
        self.value = now

    def now(self) -> datetime:
        return self.value


@pytest.mark.asyncio
async def test_cvss_v31_and_v4_are_deterministic(scope: Scope, now: datetime) -> None:
    state = InMemoryState()
    workspace_id = new_id()
    engagement = Engagement.create(workspace_id, "shop", scope, created_at=now)
    finding = Finding.draft(
        engagement.id,
        (AssetId(new_id()),),
        "root cause",
        "authorization",
        "orders",
        "Cross-role read",
        "summary",
        "Authorize objects",
        created_at=now,
    )
    async with InMemoryUnitOfWork(state) as uow:
        await uow.engagements.add(workspace_id, engagement)
        await uow.findings.add(workspace_id, finding)
        await uow.commit()
    service = SeverityService(lambda: InMemoryUnitOfWork(state), FixedClock(now))

    v3 = await service.set_cvss(
        workspace_id,
        finding.id,
        "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H",
        rationale="Remote unauthenticated object access",
        business_risk="high",
        actor="operator",
        correlation_id=uuid4(),
    )
    v4 = await service.set_cvss(
        workspace_id,
        finding.id,
        "CVSS:4.0/AV:N/AC:L/AT:N/PR:N/UI:N/VC:H/VI:H/VA:H/SC:N/SI:N/SA:N",
        rationale="Remote unauthenticated object access",
        business_risk="high",
        actor="operator",
        correlation_id=uuid4(),
    )

    assert v3.cvss_score == 9.8 and v3.cvss_severity == "Critical"
    assert v4.cvss_score == 9.3 and v4.cvss_severity == "Critical"
    assert v4.business_risk == "high"


async def build_report(scope: Scope, now: datetime, tmp_path: Path):
    state = InMemoryState()
    workspace_id = new_id()
    engagement = Engagement.create(workspace_id, "shop", scope, created_at=now).with_goals(
        (Goal.create("goal", "proof"),), now
    )
    asset_id = AssetId(new_id())
    evidence_service = EvidenceService(lambda: InMemoryUnitOfWork(state), LocalArtifactStore(tmp_path), FixedClock(now))
    evidence_uses = []
    for role in (EvidenceRole.PROOF, EvidenceRole.VERIFICATION):
        payload = f"proof for {role.value}".encode()
        evidence = await evidence_service.capture(
            workspace_id,
            engagement.id,
            payload,
            "text/plain",
            "user_a",
            role,
            "test",
            source_action_id=ActionId(new_id()),
            asset_ids=(asset_id,),
            scope_version=1,
            target_build="build-1",
            session_version="session-1",
            quote=EvidenceQuote(payload.decode(), 0, len(payload)),
            actor="test",
            correlation_id=uuid4(),
        )
        evidence_uses.append(EvidenceUse(evidence.id, role))
    confirmed = Finding.draft(
        engagement.id,
        (asset_id,),
        "root cause",
        "authorization",
        "orders",
        "Cross-role <script>alert(1)</script>",
        "summary",
        "Authorize objects",
        demonstrated_impact="Private order returned",
        created_at=now,
    )
    confirmed = (
        confirmed.submit(tuple(evidence_uses), now)
        .start_validation(now)
        .confirm(tuple(evidence_uses), "Independent replay accepted", now)
    )
    rejected = Finding.draft(
        engagement.id,
        (asset_id,),
        "other root cause",
        "injection",
        "search",
        "Rejected candidate",
        "summary",
        "Validate input",
        created_at=now,
    )
    rejected = rejected.submit((), now).start_validation(now).reject("Negative control matched", now)
    async with InMemoryUnitOfWork(state) as uow:
        await uow.engagements.add(workspace_id, engagement)
        await uow.findings.add(workspace_id, confirmed)
        await uow.findings.add(workspace_id, rejected)
        await uow.commit()
    reporting = ReportingService(lambda: InMemoryUnitOfWork(state), evidence_service._artifacts, FixedClock(now))
    return reporting, workspace_id, engagement, confirmed


@pytest.mark.asyncio
async def test_report_export_and_offline_zip_verification(scope: Scope, now: datetime, tmp_path: Path) -> None:
    reporting, workspace_id, engagement, confirmed = await build_report(scope, now, tmp_path)

    exported = await reporting.export(
        workspace_id,
        engagement.id,
        ("json", "md", "html", "zip", "sarif"),
        finding_id=confirmed.id,
    )

    assert b"Cross-role" in exported["json"]
    assert b"<script>" not in exported["html"]
    assert b"&lt;script&gt;" in exported["html"]
    sarif = json.loads(exported["sarif"])
    assert sarif["version"] == "2.1.0"
    assert sarif["runs"][0]["results"][0]["partialFingerprints"]["dnoscannerFindingId"] == str(confirmed.id)
    result = verify_evidence_package(exported["zip"])
    assert result.valid and result.artifact_count == 2

    with zipfile.ZipFile(io.BytesIO(exported["zip"])) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        target = manifest["artifacts"][0]["path"]
        entries = [(item, archive.read(item.filename)) for item in archive.infolist()]
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for info, payload in entries:
            archive.writestr(info, b"tampered" if info.filename == target else payload)
    tampered = verify_evidence_package(buffer.getvalue())

    assert not tampered.valid
    assert any("hash mismatch" in item for item in tampered.issues)

    archive_path = tmp_path / "evidence.zip"
    archive_path.write_bytes(exported["zip"])
    verified = CliRunner().invoke(cli, ["evidence", "verify", str(archive_path)])
    assert verified.exit_code == 0
    assert '"valid": true' in verified.output


def test_offline_zip_rejects_oversized_metadata_before_reading(monkeypatch: pytest.MonkeyPatch) -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("manifest.json", b"{}")
    payload = bytearray(buffer.getvalue())
    central_header = payload.rfind(b"PK\x01\x02")
    assert central_header >= 0
    struct.pack_into("<I", payload, central_header + 24, 100_000_001)

    def unexpected_read(*args: object) -> bytes:
        raise AssertionError("Archive content must not be read after failed preflight")

    monkeypatch.setattr(zipfile.ZipFile, "read", unexpected_read)
    result = verify_evidence_package(bytes(payload))

    assert not result.valid
    assert "Metadata exceeds size limit: manifest.json" in result.issues


def test_offline_zip_rejects_backslash_traversal() -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("..\\evil", b"bad")

    result = verify_evidence_package(buffer.getvalue())

    assert not result.valid
    assert any("Unsafe archive path" in issue for issue in result.issues)
