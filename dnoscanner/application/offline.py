from __future__ import annotations

import io
import stat
import zipfile

from pydantic import ValidationError

from dnoscanner.contracts.reporting import EngagementReport, EvidencePackageManifest, OfflineVerificationResult
from dnoscanner.domain.common import Fingerprint

MAX_FILES = 1000
MAX_TOTAL_BYTES = 100_000_000
MAX_METADATA_BYTES = 5_000_000
MAX_COMPRESSION_RATIO = 1000


def verify_evidence_package(payload: bytes) -> OfflineVerificationResult:
    issues: list[str] = []
    try:
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            infos = archive.infolist()
            issues.extend(_preflight(infos))
            if issues:
                return OfflineVerificationResult(valid=False, issues=tuple(issues))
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
            issues.extend(
                f"Unexpected archive entry: {name}" for name in (item.filename for item in infos) if name not in allowed
            )
            return OfflineVerificationResult(
                valid=not issues,
                issues=tuple(issues),
                artifact_count=len(manifest.artifacts),
            )
    except (zipfile.BadZipFile, ValidationError, KeyError, ValueError) as exc:
        issues.append(f"Invalid evidence package: {type(exc).__name__}")
        return OfflineVerificationResult(valid=False, issues=tuple(issues))


def _preflight(infos: list[zipfile.ZipInfo]) -> tuple[str, ...]:
    if len(infos) > MAX_FILES:
        return ("Archive contains too many files",)
    issues: list[str] = []
    names = [item.filename for item in infos]
    if len(set(names)) != len(names):
        issues.append("Archive contains duplicate paths")
    total = 0
    for item in infos:
        normalized = item.filename.replace("\\", "/")
        first_part = normalized.split("/", 1)[0]
        if normalized.startswith("/") or ".." in normalized.split("/") or ":" in first_part or item.is_dir():
            issues.append(f"Unsafe archive path: {item.filename}")
        if stat.S_ISLNK(item.external_attr >> 16):
            issues.append(f"Archive contains a symlink: {item.filename}")
        if item.filename in {"manifest.json", "report.json"} and item.file_size > MAX_METADATA_BYTES:
            issues.append(f"Metadata exceeds size limit: {item.filename}")
        if item.file_size > MAX_TOTAL_BYTES:
            issues.append(f"Archive entry exceeds size limit: {item.filename}")
        if item.compress_size == 0 and item.file_size > 0:
            issues.append(f"Archive entry has invalid compression metadata: {item.filename}")
        elif item.compress_size > 0 and item.file_size // item.compress_size > MAX_COMPRESSION_RATIO:
            issues.append(f"Archive entry exceeds compression ratio limit: {item.filename}")
        total += item.file_size
    if total > MAX_TOTAL_BYTES:
        issues.append("Archive exceeds uncompressed size limit")
    return tuple(issues)
