from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

import httpx

from dnoscanner.contracts.mailbox import MailFilter, MailMessageSummary

from .parsing import message_text


class MailpitProvider:
    def __init__(
        self,
        base_url: str,
        *,
        timeout: float = 10,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._client = httpx.AsyncClient(base_url=base_url.rstrip("/"), timeout=timeout, transport=transport)

    async def allocate_mailbox(self, email: str) -> str:
        return email

    async def wait_message(self, filter: MailFilter, timeout_seconds: float) -> MailMessageSummary:
        deadline = asyncio.get_running_loop().time() + timeout_seconds
        while True:
            response = await self._client.get("/api/v1/messages")
            response.raise_for_status()
            for value in response.json().get("messages", []):
                message = self._summary(value)
                recipients = {item.lower() for item in message.recipients}
                if filter.recipient.lower() not in recipients:
                    continue
                if filter.subject_contains.lower() not in message.subject.lower():
                    continue
                if (
                    filter.newer_than is not None
                    and message.created_at is not None
                    and message.created_at <= filter.newer_than
                ):
                    continue
                return message
            if asyncio.get_running_loop().time() >= deadline:
                raise TimeoutError("Mailbox message did not arrive before deadline")
            await asyncio.sleep(min(1.0, max(0.05, deadline - asyncio.get_running_loop().time())))

    async def read_message(self, message_id: str) -> bytes:
        response = await self._client.get(f"/api/v1/message/{message_id}/raw")
        response.raise_for_status()
        return response.content

    async def extract_otp(self, message_id: str) -> str | None:
        _, _, otp = message_text(await self.read_message(message_id))
        return otp

    async def extract_links(self, message_id: str) -> tuple[str, ...]:
        _, links, _ = message_text(await self.read_message(message_id))
        return links

    async def delete(self, message_id: str) -> None:
        response = await self._client.delete(f"/api/v1/message/{message_id}")
        response.raise_for_status()

    async def retain(self, message_id: str) -> None:
        return None

    @staticmethod
    def _summary(value: dict[str, Any]) -> MailMessageSummary:
        recipients = []
        for item in value.get("To", []):
            if isinstance(item, dict) and item.get("Address"):
                recipients.append(item["Address"])
            elif isinstance(item, str):
                recipients.append(item)
        created = value.get("Created") or value.get("Date")
        return MailMessageSummary(
            id=str(value.get("ID") or value.get("Id")),
            subject=value.get("Subject", ""),
            recipients=tuple(recipients),
            created_at=datetime.fromisoformat(created.replace("Z", "+00:00")) if created else None,
        )
