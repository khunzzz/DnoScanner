from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest
from pydantic_ai.models.test import TestModel

from dnoscanner.config import ProviderConfig
from dnoscanner.domain.evidence import Evidence, EvidenceRole
from dnoscanner.domain.finding import FindingId
from dnoscanner.domain.ids import AssetId, new_id
from dnoscanner.domain.verification import VerificationProfile
from dnoscanner.infrastructure.agents.verifier import PydanticAIVerifier
from dnoscanner.infrastructure.artifacts.local import LocalArtifactStore
from dnoscanner.ports.verifiers import Verdict, VerificationContext


@pytest.mark.asyncio
async def test_verifier_reads_redacted_bounded_evidence(now: datetime, tmp_path: Path) -> None:
    artifacts = LocalArtifactStore(tmp_path)
    engagement_id = new_id()
    raw_artifact = await artifacts.put(engagement_id, b"raw-secret", "text/plain", "user_a", acl=("sensitive",))
    raw = Evidence.capture(raw_artifact, EvidenceRole.PROOF, "test", captured_at=now)
    redacted_artifact = await artifacts.put(engagement_id, b"public proof", "text/plain", "user_a")
    redacted = raw.redacted(redacted_artifact)
    verifier = PydanticAIVerifier(ProviderConfig(kind="local", model="test"), artifacts)

    raw_view = await verifier._view(raw)
    redacted_view = await verifier._view(redacted)

    assert raw_view["text"] is None
    assert redacted_view["text"] == "public proof"
    assert redacted_view["redacted"] is True


@pytest.mark.asyncio
async def test_verifier_returns_structured_independent_verdict(now: datetime, tmp_path: Path) -> None:
    artifacts = LocalArtifactStore(tmp_path)
    model = TestModel(
        custom_output_args={"verdict": "confirmed", "notes": ["Proof and verification agree"]},
        model_name="verifier-test",
    )
    verifier = PydanticAIVerifier(ProviderConfig(kind="local", model="test"), artifacts, model=model)
    context = VerificationContext(
        finding_id=FindingId(new_id()),
        vulnerability_class="authorization",
        asset_ids=(AssetId(new_id()),),
        evidence=(),
        profile=VerificationProfile("generic", 1),
    )

    result = await verifier.verify(context)

    assert result.verdict == Verdict.CONFIRMED
    assert result.notes == ("Proof and verification agree",)
