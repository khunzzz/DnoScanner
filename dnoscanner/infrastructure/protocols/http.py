from __future__ import annotations

from dnoscanner.contracts.extensions import ExtensionHealth, HealthStatus
from dnoscanner.contracts.protocols import (
    MessageDirection,
    ProtocolDescriptor,
    ProtocolKind,
    ProtocolMessage,
    ProtocolRequest,
    ProtocolResult,
)
from dnoscanner.contracts.traffic import ConnectionProvenance, EndpointEvidence
from dnoscanner.ports.execution import ResolvedEndpoint
from dnoscanner.ports.http import HttpRequestData, HttpTransport


class HttpxProtocolAdapter:
    def __init__(self, transport: HttpTransport) -> None:
        self._transport = transport

    def descriptor(self) -> ProtocolDescriptor:
        return ProtocolDescriptor(
            name="httpx",
            version="1.0.0",
            protocols=(ProtocolKind.HTTP1, ProtocolKind.HTTP2),
        )

    async def health(self) -> ExtensionHealth:
        return ExtensionHealth(status=HealthStatus.HEALTHY)

    async def execute(self, request: ProtocolRequest, endpoint: ResolvedEndpoint) -> ProtocolResult:
        if not self.descriptor().supports(request.protocol):
            raise ValueError("HTTP adapter supports only HTTP/1.1 and HTTP/2")
        response = await self._transport.send(
            HttpRequestData(
                method=request.method,
                url=request.url,
                headers=request.headers,
                body=request.body,
            ),
            endpoint,
            timeout_seconds=request.timeout_seconds,
            max_response_bytes=request.max_response_bytes,
        )
        if request.protocol == ProtocolKind.HTTP2 and response.http_version != "HTTP/2":
            raise RuntimeError("HTTP/2 was required but the peer negotiated another protocol")
        connection = None
        if response.connection is not None:
            connection = ConnectionProvenance(
                resolved=EndpointEvidence(host=endpoint.ip, port=endpoint.port, family=endpoint.family),
                connected=response.connection.connected,
                kind=response.connection.kind,
                transformations=response.connection.transformations,
            )
        return ProtocolResult(
            protocol=ProtocolKind.HTTP2 if response.http_version == "HTTP/2" else ProtocolKind.HTTP1,
            http_version=response.http_version,
            status_code=response.status_code,
            messages=(ProtocolMessage(sequence=0, direction=MessageDirection.INBOUND, data=response.body),),
            duration_ms=response.duration_ms,
            connection=connection,
        )
