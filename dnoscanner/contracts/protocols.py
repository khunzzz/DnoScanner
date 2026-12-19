from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from dnoscanner.contracts.traffic import ConnectionProvenance


class ProtocolKind(StrEnum):
    HTTP1 = "http1"
    HTTP2 = "http2"
    WEBSOCKET = "websocket"
    SSE = "sse"


class MessageDirection(StrEnum):
    INBOUND = "inbound"
    OUTBOUND = "outbound"


class ProtocolDescriptor(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    api_version: Literal[1] = 1
    name: str = Field(pattern=r"^[a-z][a-z0-9._-]+$")
    version: str = Field(pattern=r"^[0-9]+\.[0-9]+\.[0-9]+$")
    protocols: tuple[ProtocolKind, ...]

    def supports(self, protocol: ProtocolKind) -> bool:
        return protocol in self.protocols


class ProtocolRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    protocol: ProtocolKind
    method: str = Field(default="GET", pattern=r"^[A-Z]+$")
    url: str
    headers: tuple[tuple[str, str], ...] = ()
    body: bytes = b""
    timeout_seconds: float = Field(default=10, gt=0, le=60)
    max_response_bytes: int = Field(default=262_144, gt=0, le=1_048_576)
    max_messages: int = Field(default=100, gt=0, le=1000)


class ProtocolMessage(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    sequence: int = Field(ge=0)
    direction: MessageDirection
    data: bytes
    event: str | None = None
    message_id: str | None = None


class ProtocolResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    protocol: ProtocolKind
    http_version: str
    status_code: int | None = Field(default=None, ge=100, le=599)
    messages: tuple[ProtocolMessage, ...]
    duration_ms: int = Field(ge=0)
    connection: ConnectionProvenance | None = None
    truncated: bool = False
