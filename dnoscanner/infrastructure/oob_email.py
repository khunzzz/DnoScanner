from __future__ import annotations

import socket
from uuid import UUID

from aiosmtpd.controller import Controller
from aiosmtpd.smtp import SMTP, Envelope, Session

from dnoscanner.application.errors import AggregateNotFound
from dnoscanner.application.oob import OOBService
from dnoscanner.domain.errors import InvalidTransition
from dnoscanner.domain.ids import OOBInteractionId, WorkspaceId

MAX_EMAIL_BYTES = 1_000_000


class OOBEmailHandler:
    def __init__(self, service: OOBService, domain: str) -> None:
        self._service = service
        self._domain = domain.lower().rstrip(".")

    async def handle_DATA(self, server: SMTP, session: Session, envelope: Envelope) -> str:
        del server, session
        correlation = self._correlation(tuple(envelope.rcpt_tos))
        if correlation is None:
            return "550 Unknown OOB recipient"
        workspace_id, interaction_id = correlation
        content = envelope.original_content or envelope.content or b""
        payload = content.encode("utf-8") if isinstance(content, str) else content
        if len(payload) > MAX_EMAIL_BYTES:
            return "552 OOB message exceeds size limit"
        try:
            await self._service.record(
                workspace_id,
                interaction_id,
                payload,
                source="smtp",
                actor="oob-email-receiver",
                correlation_id=interaction_id,
            )
        except (AggregateNotFound, InvalidTransition):
            return "550 OOB interaction is unavailable"
        return "250 OOB interaction recorded"

    def _correlation(self, recipients: tuple[str, ...]) -> tuple[WorkspaceId, OOBInteractionId] | None:
        expected_suffix = f"@{self._domain}"
        for recipient in recipients:
            normalized = recipient.lower()
            if not normalized.endswith(expected_suffix):
                continue
            local = normalized[: -len(expected_suffix)]
            workspace, separator, interaction = local.partition(".")
            if not separator:
                continue
            try:
                return WorkspaceId(UUID(workspace)), OOBInteractionId(UUID(interaction))
            except ValueError:
                continue
        return None


class EmailCallbackServer:
    def __init__(self, service: OOBService, domain: str, host: str = "127.0.0.1", port: int = 0) -> None:
        if port == 0:
            with socket.socket() as listener:
                listener.bind((host, 0))
                port = int(listener.getsockname()[1])
        self._controller = Controller(
            OOBEmailHandler(service, domain),
            hostname=host,
            port=port,
            data_size_limit=MAX_EMAIL_BYTES,
            enable_SMTPUTF8=False,
        )

    @property
    def port(self) -> int:
        return self._controller.port

    def start(self) -> None:
        self._controller.start()

    def stop(self) -> None:
        self._controller.stop()
