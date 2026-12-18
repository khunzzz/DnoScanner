from __future__ import annotations

import ipaddress
import socket
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit


class ScopeDenied(ValueError):
    pass


def origin(value: str, default_scheme: str) -> tuple[str, str, int]:
    parsed = urlsplit(value if "://" in value else f"{default_scheme}://{value}")
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ScopeDenied("Only HTTP(S) egress is supported")
    if parsed.username or parsed.password:
        raise ScopeDenied("Credentials in URLs are forbidden")
    host = parsed.hostname.rstrip(".").encode("idna").decode("ascii").lower()
    return parsed.scheme, host, parsed.port or (443 if parsed.scheme == "https" else 80)


def origin_key(value: tuple[str, str, int]) -> str:
    scheme, host, port = value
    rendered = f"[{host}]" if ":" in host else host
    return f"{scheme}://{rendered}:{port}"


def resolve(config: dict[str, Any], target: tuple[str, str, int]) -> tuple[str, int]:
    assert_active(config)
    if origin_key(target) not in config["origins"]:
        raise ScopeDenied(f"Origin is outside scope: {origin_key(target)}")
    never = [ipaddress.ip_network(value) for value in config.get("never_networks", [])]
    allowed = [ipaddress.ip_network(value) for value in config.get("networks", [])]
    try:
        records = socket.getaddrinfo(target[1], target[2], 0, socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ScopeDenied("DNS resolution failed") from exc
    for _, _, _, _, sockaddr in records:
        address = ipaddress.ip_address(sockaddr[0])
        if any(address in network for network in never):
            continue
        if allowed and not any(address in network for network in allowed):
            continue
        return str(address), int(sockaddr[1])
    raise ScopeDenied("No resolved address is allowed by scope")


def assert_active(config: dict[str, Any]) -> None:
    now = datetime.now(UTC)
    revoked = config.get("revoked_at")
    expires = config.get("expires_at")
    if revoked and datetime.fromisoformat(revoked.replace("Z", "+00:00")) <= now:
        raise ScopeDenied("Scope has been revoked")
    if expires and datetime.fromisoformat(expires.replace("Z", "+00:00")) <= now:
        raise ScopeDenied("Scope has expired")


def sanitized_path(value: str) -> str:
    parsed = urlsplit(value)
    query = urlencode(
        [
            (
                name,
                "[redacted]"
                if any(mark in name.lower() for mark in ("token", "secret", "password", "session"))
                else item,
            )
            for name, item in parse_qsl(parsed.query, keep_blank_values=True)
        ]
    )
    return urlunsplit(("", "", parsed.path or "/", query, ""))
