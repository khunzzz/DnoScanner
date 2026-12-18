from __future__ import annotations

import ipaddress
import socket
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from .config import ConfigError, EngagementConfig
from .models import Origin


class ScopeError(ValueError):
    pass


@dataclass(frozen=True)
class ResolvedAddress:
    ip: str
    port: int
    family: int


class Scope:
    def __init__(self, config: EngagementConfig):
        self.origins: dict[str, Origin] = {}
        self.tcp_targets: set[tuple[str, int]] = set()
        self.networks = tuple(ipaddress.ip_network(value) for value in config.allowed_cidrs)
        for value in config.web_targets:
            parsed = urlsplit(value)
            origin = Origin(parsed.scheme, parsed.hostname or "", parsed.port or 80)
            self.origins[origin.key] = origin
        for value in config.tcp_targets:
            parsed = urlsplit(f"//{value}")
            if parsed.hostname is None or parsed.port is None:
                raise ConfigError(f"Invalid normalized TCP target: {value}")
            self.tcp_targets.add((parsed.hostname, parsed.port))

    def origin(self, value: str) -> Origin:
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ScopeError(f"Out-of-scope URL: {value}")
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        key = Origin(parsed.scheme, parsed.hostname.rstrip(".").lower(), port).key
        try:
            return self.origins[key]
        except KeyError as exc:
            raise ScopeError(f"Origin is not explicitly allowed: {key}") from exc

    def path(self, origin: Origin, path: str) -> str:
        parsed = urlsplit(path)
        if parsed.scheme or parsed.netloc:
            candidate = self.origin(path)
            if candidate != origin:
                raise ScopeError("Cross-origin task rejected")
            path = parsed.path
        if not path.startswith("/"):
            path = "/" + path
        return path.split("?", 1)[0].split("#", 1)[0] or "/"

    def tcp(self, host: str, port: int) -> None:
        if (host.rstrip(".").lower(), port) not in self.tcp_targets:
            raise ScopeError(f"TCP target is not explicitly allowed: {host}:{port}")

    def resolve(self, host: str, port: int) -> ResolvedAddress:
        try:
            records = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise ScopeError(f"DNS resolution failed for {host}: {exc}") from exc
        if not records:
            raise ScopeError(f"DNS returned no addresses for {host}")
        allowed: list[tuple[int, tuple[Any, ...]]] = []
        for family, _, _, _, sockaddr in records:
            address = ipaddress.ip_address(sockaddr[0])
            if self.networks and not any(address in network for network in self.networks):
                continue
            allowed.append((int(family), sockaddr))
        if not allowed:
            raise ScopeError(f"No resolved address for {host} is inside allowed_cidrs")
        selected_family, selected_sockaddr = allowed[0]
        return ResolvedAddress(
            str(selected_sockaddr[0]),
            int(selected_sockaddr[1]),
            selected_family,
        )

    def validate_dns(self) -> list[str]:
        messages = []
        for origin in self.origins.values():
            address = self.resolve(origin.host, origin.port)
            messages.append(f"{origin.key} -> {address.ip}")
        for host, port in sorted(self.tcp_targets):
            address = self.resolve(host, port)
            messages.append(f"tcp://{host}:{port} -> {address.ip}")
        return messages
