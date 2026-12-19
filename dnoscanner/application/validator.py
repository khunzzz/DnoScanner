from __future__ import annotations

from dnoscanner.domain.engagement import Engagement
from dnoscanner.domain.evidence import Evidence, EvidenceRole
from dnoscanner.domain.finding import Finding
from dnoscanner.domain.ids import EvidenceId
from dnoscanner.domain.verification import ValidationIssue, ValidationReport, VerificationProfile
from dnoscanner.ports.artifacts import ArtifactIntegrityError, ArtifactStore


class FindingValidator:
    def __init__(self, artifacts: ArtifactStore) -> None:
        self._artifacts = artifacts

    async def validate(
        self,
        finding: Finding,
        evidence: dict[EvidenceId, Evidence | None],
        engagement: Engagement,
        profile: VerificationProfile,
        *,
        expected_target_build: str,
    ) -> ValidationReport:
        issues: list[ValidationIssue] = []
        roles = {use.role for use in finding.evidence}
        issues.extend(
            ValidationIssue("missing_evidence_role", f"Missing {required_role.value} evidence")
            for required_role in profile.required_roles
            if required_role not in roles
        )
        verification_count = sum(use.role == EvidenceRole.VERIFICATION for use in finding.evidence)
        if verification_count < profile.minimum_verifications:
            issues.append(
                ValidationIssue(
                    "insufficient_reproduction",
                    f"Requires {profile.minimum_verifications} independent verification evidence items",
                )
            )
        if not finding.demonstrated_impact.strip():
            issues.append(ValidationIssue("missing_demonstrated_impact", "Demonstrated impact must be explicit"))

        proof_sessions: set[str] = set()
        verification_sessions: set[str] = set()
        for use in finding.evidence:
            item = evidence.get(use.evidence_id)
            if item is None:
                issues.append(ValidationIssue("missing_evidence", "Evidence record does not exist", use.evidence_id))
                continue
            if item.role != use.role:
                issues.append(
                    ValidationIssue(
                        "evidence_role_mismatch",
                        f"Finding role {use.role.value} differs from evidence role {item.role.value}",
                        item.id,
                    )
                )
            if item.engagement_id != finding.engagement_id or item.artifact.engagement_id != finding.engagement_id:
                issues.append(ValidationIssue("wrong_engagement", "Evidence belongs to another engagement", item.id))
            if not item.asset_ids or not set(item.asset_ids).issubset(finding.asset_ids):
                issues.append(ValidationIssue("asset_mismatch", "Evidence is not bound to finding assets", item.id))
            if item.scope_version != engagement.scope.version:
                issues.append(ValidationIssue("scope_mismatch", "Evidence was captured under another scope", item.id))
            if item.target_build != expected_target_build:
                issues.append(
                    ValidationIssue(
                        "stale_evidence",
                        f"Evidence target build {item.target_build} differs from {expected_target_build}",
                        item.id,
                    )
                )
            if item.target_build == "unknown" or item.session_version == "unknown":
                issues.append(
                    ValidationIssue("unknown_identity", "Target build and session identity are required", item.id)
                )
            if use.role == EvidenceRole.PROOF:
                proof_sessions.add(item.session_version)
            if use.role == EvidenceRole.VERIFICATION:
                verification_sessions.add(item.session_version)
            if (
                use.role in {EvidenceRole.PROOF, EvidenceRole.VERIFICATION}
                and item.artifact.source_action_id is None
                and item.source != "operator"
            ):
                issues.append(
                    ValidationIssue("missing_action_provenance", "Proof requires source action provenance", item.id)
                )
            await self._validate_artifact(item, issues)
        if proof_sessions and verification_sessions and not verification_sessions.issubset(proof_sessions):
            issues.append(ValidationIssue("session_mismatch", "Verification session differs from proof session"))
        return ValidationReport(tuple(issues))

    async def _validate_artifact(self, evidence: Evidence, issues: list[ValidationIssue]) -> None:
        try:
            payload = await self._artifacts.get(evidence.artifact)
        except (ArtifactIntegrityError, OSError) as exc:
            issues.append(ValidationIssue("artifact_integrity", str(exc), evidence.id))
            return
        quote = evidence.quote
        if quote is None:
            return
        encoded = quote.text.encode("utf-8")
        if len(encoded) != quote.byte_length:
            issues.append(
                ValidationIssue("quote_length_mismatch", "Quote byte length differs from UTF-8 text", evidence.id)
            )
            return
        end = quote.byte_offset + quote.byte_length
        if end > len(payload):
            issues.append(ValidationIssue("quote_out_of_bounds", "Quote range exceeds artifact size", evidence.id))
            return
        if payload[quote.byte_offset : end] != encoded:
            issues.append(
                ValidationIssue("quote_mismatch", "Exact quote is absent at the declared byte range", evidence.id)
            )
