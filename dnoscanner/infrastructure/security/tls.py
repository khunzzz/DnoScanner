from __future__ import annotations

import ssl
from pathlib import Path

from pydantic import BaseModel, ConfigDict


class MutualTLSConfig(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    certificate: Path
    private_key: Path
    certificate_authority: Path
    certificate_revocation_list: Path | None = None


def create_server_context(config: MutualTLSConfig) -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.load_cert_chain(config.certificate, config.private_key)
    context.load_verify_locations(cafile=config.certificate_authority)
    context.verify_mode = ssl.CERT_REQUIRED
    _load_crl(context, config)
    return context


def create_client_context(config: MutualTLSConfig) -> ssl.SSLContext:
    context = ssl.create_default_context(cafile=config.certificate_authority)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.load_cert_chain(config.certificate, config.private_key)
    _load_crl(context, config)
    return context


def _load_crl(context: ssl.SSLContext, config: MutualTLSConfig) -> None:
    if config.certificate_revocation_list is not None:
        context.load_verify_locations(cafile=config.certificate_revocation_list)
        context.verify_flags |= ssl.VERIFY_CRL_CHECK_LEAF
