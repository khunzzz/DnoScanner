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


def parse_sse(payload: bytes, *, max_messages: int) -> tuple[tuple[ProtocolMessage, ...], bool]:
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("SSE stream must contain UTF-8") from exc
    messages: list[ProtocolMessage] = []
    data: list[str] = []
    event = "message"
    message_id: str | None = None
    truncated = False

    def dispatch() -> bool:
        nonlocal data, event, truncated
        if not data:
            event = "message"
            return True
        if len(messages) == max_messages:
            truncated = True
            return False
        messages.append(
            ProtocolMessage(
                sequence=len(messages),
                direction=MessageDirection.INBOUND,
                data="\n".join(data).encode(),
                event=event,
                message_id=message_id,
            )
        )
        data = []
        event = "message"
        return True

    for line in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if not line:
            if not dispatch():
                break
            continue
        if line.startswith(":"):
            continue
        field, separator, value = line.partition(":")
        if separator and value.startswith(" "):
            value = value[1:]
        match field:
            case "data":
                data.append(value)
            case "event":
                event = value or "message"
            case "id" if "\x00" not in value:
                message_id = value
            case _:
                continue
    return tuple(messages), truncated


class ServerSentEventsAdapter:
    def __init__(self, transport: HttpTransport) -> None:
        self._transport = transport

    def descriptor(self) -> ProtocolDescriptor:
        return ProtocolDescriptor(name="httpx-sse", version="1.0.0", protocols=(ProtocolKind.SSE,))

    async def health(self) -> ExtensionHealth:
        return ExtensionHealth(status=HealthStatus.HEALTHY)

    async def execute(self, request: ProtocolRequest, endpoint: ResolvedEndpoint) -> ProtocolResult:
        if request.protocol != ProtocolKind.SSE or request.method != "GET" or request.body:
            raise ValueError("SSE adapter requires a bodyless GET SSE request")
        response = await self._transport.send(
            HttpRequestData(method="GET", url=request.url, headers=request.headers),
            endpoint,
            timeout_seconds=request.timeout_seconds,
            max_response_bytes=request.max_response_bytes,
        )
        content_type = next((value for name, value in response.headers if name.lower() == "content-type"), "")
        if response.status_code != 200 or content_type.partition(";")[0].strip().lower() != "text/event-stream":
            raise RuntimeError("SSE endpoint returned an invalid response")
        messages, truncated = parse_sse(response.body, max_messages=request.max_messages)
        connection = None
        if response.connection is not None:
            connection = ConnectionProvenance(
                resolved=EndpointEvidence(host=endpoint.ip, port=endpoint.port, family=endpoint.family),
                connected=response.connection.connected,
                kind=response.connection.kind,
                transformations=response.connection.transformations,
            )
        return ProtocolResult(
            protocol=ProtocolKind.SSE,
            http_version=response.http_version,
            status_code=response.status_code,
            messages=messages,
            duration_ms=response.duration_ms,
            connection=connection,
            truncated=truncated,
        )
