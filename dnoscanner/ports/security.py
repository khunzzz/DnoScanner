from __future__ import annotations

from typing import Protocol

from dnoscanner.domain.security import Principal


class Authenticator(Protocol):
    async def authenticate(self, token: str) -> Principal: ...
