from __future__ import annotations

import ipaddress
import socket
import ssl
import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from h2.config import H2Configuration
from h2.connection import H2Connection
from h2.events import RequestReceived, StreamEnded
from websockets.asyncio.server import ServerConnection, serve

from dnoscanner.contracts.protocols import ProtocolKind, ProtocolRequest
from dnoscanner.infrastructure.http.transport import HttpxTransport
from dnoscanner.infrastructure.protocols import (
    HttpxProtocolAdapter,
    WebSocketProtocolAdapter,
    parse_sse,
)
from dnoscanner.ports.execution import ResolvedEndpoint


@pytest.fixture
def http2_server(tmp_path: Path) -> Iterator[socket.socket]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "localhost")])
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(datetime.now(UTC) - timedelta(minutes=1))
        .not_valid_after(datetime.now(UTC) + timedelta(hours=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    key_path = tmp_path / "h2-key.pem"
    certificate_path = tmp_path / "h2-certificate.pem"
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )
    certificate_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate_path, key_path)
    context.set_alpn_protocols(["h2"])
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()

    def handle() -> None:
        raw, _ = listener.accept()
        with raw, context.wrap_socket(raw, server_side=True) as connection:
            protocol = H2Connection(config=H2Configuration(client_side=False, header_encoding="utf-8"))
            protocol.initiate_connection()
            connection.sendall(protocol.data_to_send())
            stream_id = None
            while stream_id is None:
                events = protocol.receive_data(connection.recv(65_535))
                for event in events:
                    if isinstance(event, RequestReceived):
                        stream_id = event.stream_id
                    if isinstance(event, StreamEnded) and stream_id is not None:
                        protocol.send_headers(stream_id, [(":status", "200"), ("content-length", "2")])
                        protocol.send_data(stream_id, b"ok", end_stream=True)
                        connection.sendall(protocol.data_to_send())
                        return

    thread = threading.Thread(target=handle, daemon=True)
    thread.start()
    try:
        yield listener
    finally:
        listener.close()
        thread.join(timeout=2)


@pytest.mark.asyncio
async def test_http2_adapter_negotiates_real_h2_with_dns_pinning(http2_server: socket.socket) -> None:
    port = http2_server.getsockname()[1]
    result = await HttpxProtocolAdapter(HttpxTransport(verify=False)).execute(
        ProtocolRequest(protocol=ProtocolKind.HTTP2, url=f"https://localhost:{port}/resource"),
        ResolvedEndpoint(ip="127.0.0.1", port=port, family=2),
    )

    assert result.protocol is ProtocolKind.HTTP2
    assert result.http_version == "HTTP/2"
    assert result.status_code == 200
    assert result.messages[0].data == b"ok"


@pytest.mark.asyncio
async def test_websocket_adapter_performs_real_handshake_and_bounded_exchange() -> None:
    async def handler(socket: ServerConnection) -> None:
        assert await socket.recv() == b"hello"
        await socket.send("world")

    async with serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        result = await WebSocketProtocolAdapter().execute(
            ProtocolRequest(
                protocol=ProtocolKind.WEBSOCKET,
                url=f"ws://localhost:{port}/socket",
                body=b"hello",
            ),
            ResolvedEndpoint(ip="127.0.0.1", port=port, family=2),
        )

    assert [message.data for message in result.messages] == [b"hello", b"world"]
    assert result.status_code == 101
    assert not result.truncated


def test_sse_parser_handles_multiline_events_ids_comments_and_limits() -> None:
    messages, truncated = parse_sse(
        b": keepalive\nid: event-1\nevent: update\ndata: first\ndata: second\n\ndata: ignored-after-limit\n\n",
        max_messages=1,
    )

    assert len(messages) == 1
    assert messages[0].data == b"first\nsecond"
    assert messages[0].event == "update"
    assert messages[0].message_id == "event-1"
    assert truncated
