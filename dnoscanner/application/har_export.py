from __future__ import annotations

import base64
from urllib.parse import parse_qsl, urlsplit

from dnoscanner.contracts.traffic import TrafficExchange
from dnoscanner.domain.evidence import Evidence
from dnoscanner.domain.ids import EvidenceId


def build_har(
    exchanges: tuple[TrafficExchange, ...],
    evidence: dict[EvidenceId, Evidence],
    payloads: dict[EvidenceId, bytes],
) -> dict[str, object]:
    entries = [
        _entry(exchange, evidence, payloads)
        for exchange in sorted(exchanges, key=lambda item: (item.recorded_at, str(item.id)))
        if _compatible(exchange, evidence)
    ]
    return {"log": {"version": "1.2", "creator": {"name": "DnoScanner", "version": "1.0"}, "entries": entries}}


def _compatible(exchange: TrafficExchange, evidence: dict[EvidenceId, Evidence]) -> bool:
    if len(exchange.evidence_ids) != 2 or exchange.status_code is None:
        return False
    request = evidence.get(exchange.evidence_ids[0])
    response = evidence.get(exchange.evidence_ids[1])
    return (
        request is not None
        and response is not None
        and request.artifact.media_type == "application/http-request"
        and response.artifact.media_type == "application/http-response"
    )


def _entry(
    exchange: TrafficExchange,
    evidence: dict[EvidenceId, Evidence],
    payloads: dict[EvidenceId, bytes],
) -> dict[str, object]:
    request_id, response_id = exchange.evidence_ids
    request_head, request_body = _split(payloads[request_id])
    response_head, response_body = _split(payloads[response_id])
    request_line, *request_headers = request_head.decode("iso-8859-1").split("\r\n")
    response_line, *response_headers = response_head.decode("iso-8859-1").split("\r\n")
    method, target, request_version = request_line.split(" ", 2)
    response_version, status, reason = response_line.split(" ", 2)
    headers = [_header(line) for line in request_headers]
    response_headers_out = [_header(line) for line in response_headers]
    parsed = urlsplit(target)
    content_type = _header_value(response_headers_out, "content-type") or "application/octet-stream"
    return {
        "startedDateTime": exchange.recorded_at.isoformat(),
        "time": exchange.duration_ms,
        "request": {
            "method": method,
            "url": exchange.origin.key + target,
            "httpVersion": request_version,
            "cookies": [],
            "headers": headers,
            "queryString": [{"name": name, "value": value} for name, value in parse_qsl(parsed.query)],
            "headersSize": len(request_head) + 2,
            "bodySize": len(request_body),
            "postData": {
                "mimeType": _header_value(headers, "content-type") or "application/octet-stream",
                "text": base64.b64encode(request_body).decode("ascii"),
                "encoding": "base64",
            },
        },
        "response": {
            "status": int(status),
            "statusText": reason,
            "httpVersion": response_version,
            "cookies": [],
            "headers": response_headers_out,
            "content": {
                "size": len(response_body),
                "mimeType": content_type,
                "text": base64.b64encode(response_body).decode("ascii"),
                "encoding": "base64",
            },
            "redirectURL": _header_value(response_headers_out, "location") or "",
            "headersSize": len(response_head) + 2,
            "bodySize": len(response_body),
        },
        "cache": {},
        "timings": {"send": 0, "wait": exchange.duration_ms, "receive": 0},
        "comment": f"dnoscanner:{exchange.id}",
    }


def _split(payload: bytes) -> tuple[bytes, bytes]:
    head, separator, body = payload.partition(b"\r\n\r\n")
    if not separator:
        raise ValueError("Stored HTTP evidence is malformed")
    return head, body


def _header(line: str) -> dict[str, str]:
    name, separator, value = line.partition(":")
    if not separator:
        raise ValueError("Stored HTTP header is malformed")
    return {"name": name, "value": value.lstrip()}


def _header_value(headers: list[dict[str, str]], name: str) -> str | None:
    return next((item["value"] for item in headers if item["name"].lower() == name), None)
