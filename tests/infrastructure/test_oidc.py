from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from dnoscanner.domain.security import AuthenticationError, Role
from dnoscanner.infrastructure.security.oidc import OIDCAuthenticator


class FakeJWKS:
    def __init__(self, key) -> None:
        self.key = key

    def get_signing_key_from_jwt(self, token: str):
        return self.key


@pytest.mark.asyncio
async def test_oidc_authenticates_signed_workspace_grants() -> None:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_pem = private_key.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    workspace_id = uuid4()
    now = datetime.now(UTC)
    token = jwt.encode(
        {
            "sub": "operator-1",
            "iss": "https://issuer.test",
            "aud": "dnoscanner",
            "iat": now,
            "exp": now + timedelta(minutes=5),
            "dnoscanner_grants": [{"workspace_id": str(workspace_id), "roles": ["operator"]}],
        },
        private_key,
        algorithm="RS256",
    )
    authenticator = OIDCAuthenticator(
        "https://issuer.test/jwks.json",
        issuer="https://issuer.test",
        audience="dnoscanner",
        jwks_client=FakeJWKS(SimpleNamespace(key=public_pem)),
    )

    principal = await authenticator.authenticate(token)

    assert principal.subject == "operator-1"
    assert principal.grants[0].roles == (Role.OPERATOR,)
    assert principal.grants[0].workspace_id == workspace_id
    wrong_audience = OIDCAuthenticator(
        "https://issuer.test/jwks.json",
        issuer="https://issuer.test",
        audience="other",
        jwks_client=FakeJWKS(SimpleNamespace(key=public_pem)),
    )
    with pytest.raises(AuthenticationError) as error:
        await wrong_audience.authenticate(token)
    assert token not in str(error.value)
