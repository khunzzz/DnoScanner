from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from collections.abc import Iterable
from typing import Any


def normalize_tool_output(parser: str, payloads: Iterable[bytes], *, max_records: int = 100) -> tuple[str, ...]:
    if parser == "none":
        return ()
    records: list[str] = []
    for payload in payloads:
        for value in _records(parser, payload):
            text = _summary(parser, value)
            if text:
                records.append(text[:1000])
                if len(records) == max_records:
                    return tuple(records)
    return tuple(records)


def _records(parser: str, payload: bytes) -> Iterable[dict[str, Any]]:
    if parser == "nmap-xml":
        try:
            root = ET.fromstring(payload)  # noqa: S314
        except ET.ParseError:
            return ()
        result = []
        for host in root.findall("host"):
            address = host.find("address")
            hostname = address.get("addr", "unknown") if address is not None else "unknown"
            for port in host.findall("ports/port"):
                state = port.find("state")
                if state is not None and state.get("state") == "open":
                    result.append(
                        {
                            "host": hostname,
                            "port": port.get("portid", "unknown"),
                            "protocol": port.get("protocol", "tcp"),
                        }
                    )
        return result
    values: list[dict[str, Any]] = []
    if parser == "ffuf-json":
        try:
            document = json.loads(payload)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return ()
        if isinstance(document, dict) and isinstance(document.get("results"), list):
            values.extend(item for item in document["results"] if isinstance(item, dict))
        return values
    for line in payload.splitlines():
        try:
            value = json.loads(line)
        except (json.JSONDecodeError, UnicodeDecodeError):
            continue
        if isinstance(value, dict):
            values.append(value)
    return values


def _summary(parser: str, value: dict[str, Any]) -> str:
    if parser == "nmap-xml":
        return f"Open service: {value.get('host')}:{value.get('port')}/{value.get('protocol')}"
    if parser == "nuclei-jsonl":
        template = value.get("template-id") or value.get("templateID") or "unknown-template"
        name = value.get("info", {}).get("name") if isinstance(value.get("info"), dict) else None
        target = value.get("matched-at") or value.get("matched") or value.get("host") or "unknown-target"
        return f"Nuclei candidate (requires verification): {template} {name or ''} {target}"
    if parser == "httpx-jsonl":
        return (
            f"HTTP service: {value.get('url') or value.get('input') or 'unknown'} "
            f"status={value.get('status_code', 'unknown')}"
        )
    if parser == "ffuf-json":
        input_value = value.get("input")
        fuzz = input_value.get("FUZZ") if isinstance(input_value, dict) else None
        return f"Discovered resource: {value.get('url') or fuzz or 'unknown'} status={value.get('status', 'unknown')}"
    return ""
