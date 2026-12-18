from __future__ import annotations

import io
import stat
import zipfile

from pydantic import ValidationError

from dnoscanner.contracts.reporting import EngagementReport, EvidencePackageManifest, OfflineVerificationResult
from dnoscanner.domain.common import Fingerprint

MAX_FILES = 1000
MAX_TOTAL_BYTES = 100_000_000


def verify_evidence_package(payload: bytes) -> OfflineVerificationResult:
    issues: list[str] = []
    try:
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            infos = archive.infolist()
            if len(infos) > MAX_FILES:
                return OfflineVerificationResult(valid=False, issues=("Archive contains too many files",))
            names = [item.filename for item in infos]
            if len(set(names)) != len(names):
                issues.append("Archive contains duplicate paths")
            for item in infos:
                if item.filename.startswith(("/", "\\")) or ".." in item.filename.split("/") or item.is_dir():
                    issues.append(f"Unsafe archive path: {item.filename}")
                if stat.S_ISLNK(item.external_attr >> 16):
                    issues.append(f"Archive contains a symlink: {item.filename}")
            manifest = EvidencePackageManifest.model_validate_json(archive.read("manifest.json"))
            report = EngagementReport.model_validate_json(archive.read("report.json"))
            if report.engagement_id != manifest.engagement_id:
                issues.append("Report and manifest engagement mismatch")
            if {item.id for item in report.findings} != set(manifest.finding_ids):
                issues.append("Report and manifest finding IDs differ")
            expected_paths = {entry.path for entry in manifest.artifacts}
            if len(expected_paths) != len(manifest.artifacts):
                issues.append("Manifest contains duplicate artifact paths")
            for entry in manifest.artifacts:
                if entry.path != f"evidence/{entry.artifact_id}":
                    issues.append(f"Unexpected artifact path: {entry.path}")
                    continue
                try:
                    artifact = archive.read(entry.path)
                except KeyError:
                    issues.append(f"Missing artifact: {entry.path}")
                    continue
                if len(artifact) != entry.size:
                    issues.append(f"Artifact size mismatch: {entry.path}")
                if Fingerprint.for_bytes(artifact) != entry.sha256:
                    issues.append(f"Artifact hash mismatch: {entry.path}")
                if entry.quote is not None:
                    encoded = entry.quote.text.encode("utf-8")
                    if len(encoded) != entry.quote.byte_length:
                        issues.append(f"Quote length mismatch: {entry.path}")
                    elif (
                        artifact[entry.quote.byte_offset : entry.quote.byte_offset + entry.quote.byte_length] != encoded
                    ):
                        issues.append(f"Quote mismatch: {entry.path}")
            allowed = {"manifest.json", "report.json", *expected_paths}
            for name in names:
                if name not in allowed:
                    issues.append(f"Unexpected archive entry: {name}")
            total = sum(item.file_size for item in infos)
            if total > MAX_TOTAL_BYTES:
                issues.append("Archive exceeds uncompressed size limit")
            return OfflineVerificationResult(
                valid=not issues,
                issues=tuple(issues),
                artifact_count=len(manifest.artifacts),
            )
    except (zipfile.BadZipFile, ValidationError, KeyError, ValueError) as exc:
        issues.append(f"Invalid evidence package: {type(exc).__name__}")
        return OfflineVerificationResult(valid=False, issues=tuple(issues))
