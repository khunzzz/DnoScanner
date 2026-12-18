from __future__ import annotations

from datetime import datetime

import pytest

from dnoscanner.domain.errors import InvariantViolation
from dnoscanner.domain.hypothesis import Hypothesis, HypothesisState
from dnoscanner.domain.ids import AssetId, EngagementId, EvidenceId, new_id


def make_hypothesis(
    engagement_id: EngagementId,
    asset_id: AssetId,
    now: datetime,
    statement: str = "Role  bypass",
) -> Hypothesis:
    return Hypothesis.create(
        engagement_id,
        statement,
        (asset_id,),
        "user_a",
        "authorization",
        "cross_role_request",
        (),
        "Repeat as user_b",
        "Object is returned",
        "Access is denied",
        created_at=now,
    )


def test_hypothesis_dedup_is_canonical_and_asset_bound(
    engagement_id: EngagementId,
    asset_id: AssetId,
    now: datetime,
) -> None:
    first = make_hypothesis(engagement_id, asset_id, now)
    same = make_hypothesis(engagement_id, asset_id, now, " role   BYPASS ")
    other_asset = make_hypothesis(engagement_id, AssetId(new_id()), now)

    assert first.dedup_key == same.dedup_key
    assert first.dedup_key != other_asset.dedup_key


def test_closed_hypothesis_reopens_only_with_new_evidence(
    engagement_id: EngagementId,
    asset_id: AssetId,
    evidence_id: EvidenceId,
    now: datetime,
) -> None:
    hypothesis = make_hypothesis(engagement_id, asset_id, now).close("Falsified", now)

    with pytest.raises(InvariantViolation, match="requires new evidence"):
        hypothesis.reopen("Retry", (), now)
    with pytest.raises(InvariantViolation, match="new evidence"):
        hypothesis.reopen("Retry", (), now)

    reopened = hypothesis.reopen("New response", (evidence_id,), now)
    assert reopened.state == HypothesisState.OPEN
    assert reopened.evidence_ids == (evidence_id,)
    assert reopened.reopen_reason == "New response"

    closed = reopened.close("Falsified again", now)
    with pytest.raises(InvariantViolation, match="not already attached"):
        closed.reopen("Duplicate", (evidence_id,), now)
