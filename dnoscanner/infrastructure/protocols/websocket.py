from __future__ import annotations

import asyncio
import ssl
import time
from urllib.parse import urlsplit, urlunsplit

from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosedOK

from dnoscanner.contracts.extensions import ExtensionHealth, HealthStatus
from dnoscanner.contracts.protocols import (
    MessageDirection,
    ProtocolDescriptor,
    ProtocolKind,
    ProtocolMessage,
    ProtocolRequest,
    ProtocolResult,
)
from dnoscanner.contracts.traffic import ConnectionKind, ConnectionProvenance, EndpointEvidence
from dnoscanner.ports.execution import ResolvedEndpoint


class ProtocolLimitError(RuntimeError):
    pass


class WebSocketProtocolAdapter:
    def descriptor(self) -> ProtocolDescriptor:
        return ProtocolDescriptor(name="websockets", version="1.0.0", protocols=(ProtocolKind.WEBSOCKET,))

    async def health(self) -> ExtensionHealth:
        return ExtensionHealth(status=HealthStatus.HEALTHY)

    async def execute(self, request: ProtocolRequest, endpoint: ResolvedEndpoint) -> ProtocolResult:
        if request.protocol != ProtocolKind.WEBSOCKET or request.method != "GET":
            raise ValueError("WebSocket adapter requires a GET websocket request")
        parsed = urlsplit(request.url)
        if parsed.scheme not in {"ws", "wss"} or parsed.hostname is None:
            raise ValueError("WebSocket adapter requires a ws:// or wss:// URL")
        if parsed.username or parsed.password or parsed.fragment:
            raise ValueError("WebSocket URL cannot contain credentials or a fragment")
        if any(name.lower() == "host" for name, _ in request.headers):
            raise ValueError("Host header is controlled by the WebSocket adapter")
        port = parsed.port or (443 if parsed.scheme == "wss" else 80)
        if port != endpoint.port:
            raise ValueError("Resolved endpoint does not match the WebSocket URL")
        host = f"[{endpoint.ip}]" if ":" in endpoint.ip else endpoint.ip
        uri = urlunsplit((parsed.scheme, f"{host}:{port}", parsed.path or "/", parsed.query, ""))
        original_host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
        default_port = 443 if parsed.scheme == "wss" else 80
        host_header = original_host if port == default_port else f"{original_host}:{port}"
        ssl_context = ssl.create_default_context() if parsed.scheme == "wss" else None
        started = time.monotonic()
        messages: list[ProtocolMessage] = []
        size = len(request.body)
        if size > request.max_response_bytes:
            raise ProtocolLimitError("WebSocket message budget exceeded")
        async with asyncio.timeout(request.timeout_seconds):
            async with connect(
                uri,
                additional_headers=(*request.headers, ("Host", host_header)),
                open_timeout=request.timeout_seconds,
                close_timeout=request.timeout_seconds,
                max_size=request.max_response_bytes,
                max_queue=16,
                ping_interval=None,
                ssl=ssl_context,
                server_hostname=parsed.hostname if parsed.scheme == "wss" else None,
            ) as socket:
                if request.body:
                    await socket.send(request.body)
                    messages.append(ProtocolMessage(sequence=0, direction=MessageDirection.OUTBOUND, data=request.body))
                truncated = False
                while len(messages) < request.max_messages:
                    try:
                        incoming = await socket.recv()
                    except ConnectionClosedOK:
                        break
                    data = incoming.encode() if isinstance(incoming, str) else incoming
                    size += len(data)
                    if size > request.max_response_bytes:
                        await socket.close(code=1009)
                        raise ProtocolLimitError("WebSocket message budget exceeded")
                    messages.append(
                        ProtocolMessage(
                            sequence=len(messages),
                            direction=MessageDirection.INBOUND,
                            data=data,
                        )
                    )
                else:
                    truncated = True
                    await socket.close(code=1000)
        return ProtocolResult(
            protocol=ProtocolKind.WEBSOCKET,
            http_version="HTTP/1.1",
            status_code=101,
            messages=tuple(messages),
            duration_ms=int((time.monotonic() - started) * 1000),
            connection=ConnectionProvenance(
                resolved=EndpointEvidence(host=endpoint.ip, port=endpoint.port, family=endpoint.family),
                connected=EndpointEvidence(host=endpoint.ip, port=endpoint.port, family=endpoint.family),
                kind=ConnectionKind.DIRECT,
            ),
            truncated=truncated,
        )
