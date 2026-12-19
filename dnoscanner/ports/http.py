from __future__ import annotations

from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field

from dnoscanner.contracts.traffic import ConnectionKind, EndpointEvidence
from dnoscanner.ports.execution import ResolvedEndpoint


class HttpRequestData(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    method: str
    url: str
    headers: tuple[tuple[str, str], ...] = ()
    body: bytes = b""


class HttpConnectionMetadata(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    connected: EndpointEvidence
    kind: ConnectionKind
    transformations: tuple[str, ...] = ()


class HttpResponseData(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    status_code: int = Field(ge=100, le=599)
    reason: str
    http_version: str
    headers: tuple[tuple[str, str], ...] = ()
    body: bytes
    duration_ms: int = Field(ge=0)
    connection: HttpConnectionMetadata | None = None


class HttpTransport(Protocol):
    async def send(
        self,
        request: HttpRequestData,
        endpoint: ResolvedEndpoint,
        *,
        timeout_seconds: float,
        max_response_bytes: int,
    ) -> HttpResponseData: ...
