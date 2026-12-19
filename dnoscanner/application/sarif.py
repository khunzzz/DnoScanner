from __future__ import annotations

from dnoscanner import __version__
from dnoscanner.contracts.reporting import EngagementReport
from dnoscanner.domain.finding import Finding


def build_sarif(report: EngagementReport) -> dict[str, object]:
    classes = sorted({finding.vulnerability_class for finding in report.findings})
    rules = [{"id": item, "name": item} for item in classes]
    results = [_result(finding) for finding in sorted(report.findings, key=lambda item: str(item.id))]
    return {
        "$schema": "https://json.schemastore.org/sarif-2.1.0.json",
        "version": "2.1.0",
        "runs": [
            {
                "tool": {
                    "driver": {
                        "name": "DnoScanner",
                        "version": __version__,
                        "rules": rules,
                    }
                },
                "results": results,
            }
        ],
    }


def _result(finding: Finding) -> dict[str, object]:
    return {
        "ruleId": finding.vulnerability_class,
        "level": _level(finding.cvss_severity),
        "message": {"text": finding.summary},
        "partialFingerprints": {
            "dnoscannerFindingId": str(finding.id),
            "rootCause": finding.root_cause_fingerprint.value,
        },
        "properties": {
            "verification": finding.verification.value,
            "handling": finding.handling.value,
            "businessRisk": finding.business_risk,
        },
    }


def _level(severity: str | None) -> str:
    match severity:
        case "critical" | "high":
            return "error"
        case "medium":
            return "warning"
        case _:
            return "note"
