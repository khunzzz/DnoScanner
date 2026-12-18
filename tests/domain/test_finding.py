from __future__ import annotations

from datetime import datetime

import pytest

from dnoscanner.domain.errors import InvalidTransition, InvariantViolation
from dnoscanner.domain.evidence import Evidence, EvidenceRole
from dnoscanner.domain.finding import EvidenceUse, Finding, FindingLifecycle, HandlingState, VerificationState
from dnoscanner.domain.ids import AssetId, EngagementId, EvidenceId, new_id


def make_finding(engagement_id: EngagementId, asset_id: AssetId, now: datetime) -> Finding:
    return Finding.draft(
        engagement_id,
        (asset_id,),
        "Object lookup trusts caller supplied ID",
        "authorization",
        "orders API",
        "Cross-role order read",
        "A user can read another user's order",
        "Authorize every object access",
        demonstrated_impact="Order details were returned",
        created_at=now,
    )


def test_finding_requires_independent_verification_evidence(
    engagement_id: EngagementId,
    asset_id: AssetId,
    evidence_id: EvidenceId,
    now: datetime,
) -> None:
    finding = make_finding(engagement_id, asset_id, now)
    proof = EvidenceUse(evidence_id, EvidenceRole.PROOF)
    finding = finding.submit((proof,), now).start_validation(now)

    with pytest.raises(InvariantViolation, match="proof and verification"):
        finding.confirm((proof,), "Narrative only", now)

    verification = EvidenceUse(EvidenceId(new_id()), EvidenceRole.VERIFICATION)
    confirmed = finding.confirm((proof, verification), "Independently replayed", now)
    assert confirmed.lifecycle == FindingLifecycle.COMPLETED
    assert confirmed.verification == VerificationState.CONFIRMED

    fixed = confirmed.mark_fixed(now)
    assert fixed.handling == HandlingState.FIXED
    retest = fixed.request_retest("Target build changed", now)
    assert retest.verification == VerificationState.UNVERIFIED
    assert retest.lifecycle == FindingLifecycle.VALIDATING


def test_rejected_finding_has_machine_readable_state_and_reason(
    engagement_id: EngagementId,
    asset_id: AssetId,
    now: datetime,
) -> None:
    finding = make_finding(engagement_id, asset_id, now).submit((), now).start_validation(now)
    rejected = finding.reject("Negative control produced the same response", now)

    assert rejected.verification == VerificationState.REJECTED
    assert rejected.verification_notes == ("Negative control produced the same response",)


def test_only_confirmed_finding_can_be_fixed(engagement_id: EngagementId, asset_id: AssetId, now: datetime) -> None:
    finding = make_finding(engagement_id, asset_id, now)
    with pytest.raises(InvalidTransition, match="confirmed"):
        finding.mark_fixed(now)


def test_redaction_creates_separate_evidence(engagement_id: EngagementId) -> None:
    from dnoscanner.domain.evidence import ArtifactRef

    raw = ArtifactRef.create(engagement_id, b"token=secret", "text/plain", "user_a")
    evidence = Evidence.capture(raw, EvidenceRole.PROOF, "test")
    redacted_artifact = ArtifactRef.create(engagement_id, b"token=[redacted]", "text/plain", "user_a")

    redacted = evidence.redacted(redacted_artifact)

    assert redacted.redaction_of == evidence.id
    assert redacted.id != evidence.id
    assert raw.sha256 != redacted_artifact.sha256
