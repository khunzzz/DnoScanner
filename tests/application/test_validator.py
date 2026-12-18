from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pytest

from dnoscanner.application.validator import FindingValidator
from dnoscanner.domain.engagement import Engagement, Goal, Scope, Workspace
from dnoscanner.domain.evidence import Evidence, EvidenceQuote, EvidenceRole
from dnoscanner.domain.finding import EvidenceUse, Finding
from dnoscanner.domain.ids import ActionId, AssetId, new_id
from dnoscanner.domain.verification import VerificationProfile
from dnoscanner.infrastructure.artifacts.local import LocalArtifactStore


async def make_finding(
    engagement: Engagement,
    asset_id: AssetId,
    store: LocalArtifactStore,
    now: datetime,
    *,
    sessions: dict[EvidenceRole, str] | None = None,
) -> tuple[Finding, dict]:
    evidence = {}
    uses = []
    for role in (
        EvidenceRole.BASELINE,
        EvidenceRole.PROOF,
        EvidenceRole.VERIFICATION,
        EvidenceRole.NEGATIVE_CONTROL,
    ):
        payload = f"result for {role.value}".encode()
        artifact = await store.put(
            engagement.id,
            payload,
            "text/plain",
            "user_a",
            source_action_id=ActionId(new_id()),
            created_at=now,
        )
        session = (sessions or {}).get(role, "session-1")
        item = Evidence.capture(
            artifact,
            role,
            "test",
            quote=EvidenceQuote(payload.decode(), 0, len(payload)),
            captured_at=now,
            asset_ids=(asset_id,),
            scope_version=engagement.scope.version,
            target_build="build-1",
            session_version=session,
        )
        evidence[item.id] = item
        uses.append(EvidenceUse(item.id, role))
    finding = Finding.draft(
        engagement.id,
        (asset_id,),
        "Caller controlled object ID",
        "authorization",
        "orders API",
        "Cross-role read",
        "Another order is returned",
        "Authorize object access",
        demonstrated_impact="Private order fields were disclosed",
        created_at=now,
    )
    finding = finding.submit(tuple(uses), now).start_validation(now)
    return finding, evidence


def running_engagement(scope: Scope, now: datetime) -> Engagement:
    workspace = Workspace.create("client")
    engagement = Engagement.create(workspace.id, "shop", scope, created_at=now)
    return engagement.with_goals((Goal.create("Goal", "Proof"),), now).mark_ready(now).start(now)


@pytest.mark.asyncio
async def test_validator_accepts_complete_evidence(
    scope: Scope, now: datetime, asset_id: AssetId, tmp_path: Path
) -> None:
    engagement = running_engagement(scope, now)
    store = LocalArtifactStore(tmp_path)
    finding, evidence = await make_finding(engagement, asset_id, store, now)

    report = await FindingValidator(store).validate(
        finding,
        evidence,
        engagement,
        VerificationProfile("generic", 1),
        expected_target_build="build-1",
    )

    assert report.valid, report.reasons


@pytest.mark.asyncio
async def test_validator_rejects_wrong_quote_scope_and_stale_build(
    scope: Scope,
    now: datetime,
    asset_id: AssetId,
    tmp_path: Path,
) -> None:
    engagement = running_engagement(scope, now)
    store = LocalArtifactStore(tmp_path)
    finding, evidence = await make_finding(engagement, asset_id, store, now)
    proof = next(item for item in evidence.values() if item.role == EvidenceRole.PROOF)
    evidence[proof.id] = replace(
        proof,
        quote=EvidenceQuote("forged", 0, 6),
        scope_version=proof.scope_version + 1,
        target_build="build-2",
    )

    report = await FindingValidator(store).validate(
        finding,
        evidence,
        engagement,
        VerificationProfile("generic", 1),
        expected_target_build="build-1",
    )

    assert not report.valid
    assert {"quote_mismatch", "scope_mismatch", "stale_evidence"}.issubset({issue.code for issue in report.issues})


@pytest.mark.asyncio
async def test_validator_rejects_session_mismatch_and_missing_roles(
    scope: Scope,
    now: datetime,
    asset_id: AssetId,
    tmp_path: Path,
) -> None:
    engagement = running_engagement(scope, now)
    store = LocalArtifactStore(tmp_path)
    finding, evidence = await make_finding(
        engagement,
        asset_id,
        store,
        now,
        sessions={EvidenceRole.VERIFICATION: "session-2"},
    )
    finding = replace(finding, evidence=finding.evidence[:-1])

    report = await FindingValidator(store).validate(
        finding,
        evidence,
        engagement,
        VerificationProfile("generic", 1),
        expected_target_build="build-1",
    )

    assert not report.valid
    assert {"session_mismatch", "missing_evidence_role"}.issubset({issue.code for issue in report.issues})
