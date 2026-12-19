from __future__ import annotations

from datetime import UTC, datetime

from dnoscanner.contracts.context import ArtifactSlice, ContextSection, EvidenceReference, ObservationView
from dnoscanner.domain.common import Fingerprint, canonical_json
from dnoscanner.domain.evidence import EvidenceRole
from dnoscanner.domain.finding import EvidenceUse, Finding
from dnoscanner.domain.ids import ArtifactId, AssetId, EvidenceId, ObservationId, new_id
from dnoscanner.ports.agents import PlanningContext


def make_context() -> PlanningContext:
    now = datetime.now(UTC)
    summary = "Repeated response structure " + "x" * 300
    evidence_1 = EvidenceId(new_id())
    evidence_2 = EvidenceId(new_id())
    observations = (
        ObservationView(
            id=ObservationId(new_id()),
            source="http.replay",
            summary=summary,
            observed_at=now,
            evidence_ids=(evidence_1,),
        ),
        ObservationView(
            id=ObservationId(new_id()),
            source="http.replay",
            summary=summary,
            observed_at=now,
            evidence_ids=(evidence_2,),
        ),
        ObservationView(
            id=ObservationId(new_id()),
            source="operator.note",
            summary="Different fact",
            observed_at=now,
            evidence_ids=(),
        ),
    )
    digest = Fingerprint.for_bytes(b"same response")
    slices = tuple(
        ArtifactSlice(
            evidence_id=evidence_id,
            artifact_id=ArtifactId(new_id()),
            sha256=digest,
            media_type="text/plain",
            text="same response " + "y" * 300,
            truncated=False,
        )
        for evidence_id in (evidence_1, evidence_2)
    )
    references = tuple(
        EvidenceReference(
            id=evidence_id,
            artifact_id=artifact_id,
            role=EvidenceRole.CONTEXT,
            source="test",
            sha256=digest,
            size=100,
            captured_at=now,
            target_build="build-1",
            session_version="1",
        )
        for evidence_id, artifact_id in ((evidence_1, ArtifactId(new_id())), (evidence_2, ArtifactId(new_id())))
    )
    sections = (
        ContextSection(name="operator_goals", content_json=canonical_json(["Preserve this goal"])),
        ContextSection(
            name="observations",
            content_json=canonical_json([item.model_dump(mode="json", exclude_defaults=True) for item in observations]),
        ),
        ContextSection(
            name="artifact_slices",
            content_json=canonical_json([item.model_dump(mode="json") for item in slices]),
        ),
    )
    return PlanningContext(
        engagement_id=new_id(),
        state_hash=Fingerprint.create("test", "state"),
        goals=(),
        coverage=(),
        hypotheses=(),
        active_intents=(),
        evidence=references,
        observations=observations,
        artifact_slices=slices,
        sections=sections,
    )


def confirmed_finding(now: datetime) -> Finding:
    proof = EvidenceUse(EvidenceId(new_id()), EvidenceRole.PROOF)
    verification = EvidenceUse(EvidenceId(new_id()), EvidenceRole.VERIFICATION)
    finding = Finding.draft(
        new_id(),
        (AssetId(new_id()),),
        "object ownership",
        "authz",
        "account",
        "Cross-tenant object read",
        "Another tenant object was returned",
        "Enforce ownership",
        demonstrated_impact="Private object read",
        created_at=now,
    )
    return finding.submit((proof,), now).start_validation(now).confirm((proof, verification), "retested", now)
