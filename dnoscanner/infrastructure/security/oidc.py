from __future__ import annotations

import asyncio
from typing import Any
from uuid import UUID

import jwt
from jwt.exceptions import InvalidTokenError, PyJWKClientError
from jwt.jwks_client import PyJWKClient

from dnoscanner.domain.errors import InvariantViolation
from dnoscanner.domain.ids import WorkspaceId
from dnoscanner.domain.security import AuthenticationError, Principal, Role, WorkspaceGrant


class OIDCAuthenticator:
    def __init__(
        self,
        jwks_url: str,
        *,
        issuer: str,
        audience: str,
        jwks_client: Any = None,
    ) -> None:
        if not issuer or not audience:
            raise ValueError("OIDC issuer and audience are required")
        self._jwks = jwks_client or PyJWKClient(jwks_url)
        self._issuer = issuer
        self._audience = audience

    async def authenticate(self, token: str) -> Principal:
        try:
            signing_key = await asyncio.to_thread(self._jwks.get_signing_key_from_jwt, token)
            payload = await asyncio.to_thread(
                jwt.decode,
                token,
                signing_key.key,
                algorithms=["RS256", "ES256"],
                audience=self._audience,
                issuer=self._issuer,
                options={"require": ["sub", "exp", "iat", "iss", "aud"]},
            )
            return self._principal(payload)
        except (
            InvalidTokenError,
            PyJWKClientError,
            OSError,
            KeyError,
            TypeError,
            ValueError,
            InvariantViolation,
        ) as exc:
            raise AuthenticationError("OIDC authentication failed") from exc

    @staticmethod
    def _principal(payload: dict[str, Any]) -> Principal:
        subject = payload["sub"]
        raw_grants = payload.get("dnoscanner_grants", [])
        if not isinstance(subject, str) or not isinstance(raw_grants, list):
            raise AuthenticationError("OIDC claims are invalid")
        grants = []
        for raw in raw_grants:
            if not isinstance(raw, dict):
                raise AuthenticationError("OIDC workspace grant is invalid")
            roles = raw.get("roles")
            if not isinstance(roles, list):
                raise AuthenticationError("OIDC roles are invalid")
            grants.append(
                WorkspaceGrant(
                    WorkspaceId(UUID(str(raw["workspace_id"]))),
                    tuple(Role(str(role)) for role in roles),
                )
            )
        return Principal(subject=subject, grants=tuple(grants))
