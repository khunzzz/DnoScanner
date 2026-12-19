from __future__ import annotations

import asyncio
import ipaddress
import socket
import ssl
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from fastapi import FastAPI
from uvicorn import Config, Server

from dnoscanner.infrastructure.security.tls import MutualTLSConfig, create_client_context, create_server_context

pytestmark = pytest.mark.integration


def write_key(path: Path, key: rsa.RSAPrivateKey) -> None:
    path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    )


def certificate(
    subject_name: str,
    public_key,
    issuer_key: rsa.RSAPrivateKey,
    issuer_name: x509.Name,
    *,
    ca: bool = False,
) -> x509.Certificate:
    now = datetime.now(UTC)
    builder = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, subject_name)]))
        .issuer_name(issuer_name)
        .public_key(public_key)
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(hours=1))
        .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
    )
    if not ca:
        builder = builder.add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
    return builder.sign(issuer_key, hashes.SHA256())


@pytest.mark.asyncio
async def test_mtls_requires_client_certificate(tmp_path: Path) -> None:
    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "test-ca")])
    ca_certificate = certificate("test-ca", ca_key.public_key(), ca_key, ca_name, ca=True)
    server_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    server_certificate = certificate("127.0.0.1", server_key.public_key(), ca_key, ca_certificate.subject)
    client_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    client_certificate = certificate("worker-1", client_key.public_key(), ca_key, ca_certificate.subject)
    ca_path = tmp_path / "ca.pem"
    server_certificate_path = tmp_path / "server.pem"
    server_key_path = tmp_path / "server-key.pem"
    client_certificate_path = tmp_path / "client.pem"
    client_key_path = tmp_path / "client-key.pem"
    ca_path.write_bytes(ca_certificate.public_bytes(serialization.Encoding.PEM))
    server_certificate_path.write_bytes(server_certificate.public_bytes(serialization.Encoding.PEM))
    client_certificate_path.write_bytes(client_certificate.public_bytes(serialization.Encoding.PEM))
    write_key(server_key_path, server_key)
    write_key(client_key_path, client_key)
    server_config = MutualTLSConfig(
        certificate=server_certificate_path,
        private_key=server_key_path,
        certificate_authority=ca_path,
    )
    client_config = MutualTLSConfig(
        certificate=client_certificate_path,
        private_key=client_key_path,
        certificate_authority=ca_path,
    )
    app = FastAPI()

    @app.get("/health")
    async def health() -> dict[str, bool]:
        return {"ready": True}

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    server = Server(
        Config(
            app,
            host="127.0.0.1",
            port=port,
            log_level="error",
            access_log=False,
            ssl_context_factory=lambda _config, _factory: create_server_context(server_config),
        )
    )
    server_task = asyncio.create_task(server.serve())
    try:
        async with httpx.AsyncClient(verify=create_client_context(client_config)) as client:
            for _ in range(100):
                try:
                    response = await client.get(f"https://127.0.0.1:{port}/health")
                    break
                except httpx.ConnectError:
                    await asyncio.sleep(0.05)
            else:
                pytest.fail("mTLS server did not become ready")
        assert response.status_code == 200
        with pytest.raises(httpx.HTTPError):
            async with httpx.AsyncClient(verify=ssl.create_default_context(cafile=ca_path)) as client:
                await client.get(f"https://127.0.0.1:{port}/health")
    finally:
        server.should_exit = True
        await server_task
