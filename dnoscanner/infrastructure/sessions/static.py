from __future__ import annotations

from dnoscanner.domain.session import Session, SessionStatus
from dnoscanner.ports.http import HttpRequestData, HttpResponseData
from dnoscanner.ports.sessions import SessionUpdate, SessionValidation


class StaticSessionStrategy:
    name = "static"

    async def observe(self, session: Session) -> SessionValidation:
        return SessionValidation(valid=session.status == SessionStatus.ACTIVE)

    async def validate(self, session: Session) -> SessionValidation:
        return await self.observe(session)

    async def login(self, session: Session) -> SessionUpdate:
        raise NotImplementedError("Static sessions require an explicit login strategy")

    async def refresh(self, session: Session) -> SessionUpdate:
        raise NotImplementedError("Static sessions cannot refresh automatically")

    async def before_request(self, session: Session, request: HttpRequestData) -> HttpRequestData:
        return request

    async def after_response(self, session: Session, response: HttpResponseData) -> SessionUpdate | None:
        return None

    def challenge(self, response: HttpResponseData) -> bool:
        return response.status_code in {401, 403}
