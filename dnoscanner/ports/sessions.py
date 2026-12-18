from __future__ import annotations

from typing import Protocol

from pydantic import BaseModel, ConfigDict

from dnoscanner.domain.secrets import SecretRef
from dnoscanner.domain.session import Session, SessionCredential
from dnoscanner.ports.http import HttpRequestData, HttpResponseData


class SessionValidation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    valid: bool
    identity_marker_hash: str | None = None
    reason: str = ""


class SessionUpdate(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    secret_refs: tuple[SecretRef, ...] = ()
    credentials: tuple[SessionCredential, ...] = ()
    identity_marker_hash: str | None = None


class SessionStrategy(Protocol):
    @property
    def name(self) -> str: ...

    async def observe(self, session: Session) -> SessionValidation: ...

    async def validate(self, session: Session) -> SessionValidation: ...

    async def login(self, session: Session) -> SessionUpdate: ...

    async def refresh(self, session: Session) -> SessionUpdate: ...

    async def before_request(self, session: Session, request: HttpRequestData) -> HttpRequestData: ...

    async def after_response(self, session: Session, response: HttpResponseData) -> SessionUpdate | None: ...

    def challenge(self, response: HttpResponseData) -> bool: ...
