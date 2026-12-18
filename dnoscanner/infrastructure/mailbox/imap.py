from __future__ import annotations

import asyncio
import imaplib
from email import policy
from email.parser import BytesParser

from dnoscanner.contracts.mailbox import MailFilter, MailMessageSummary

from .parsing import message_text


class IMAPProvider:
    def __init__(self, host: str, username: str, password: str, *, port: int = 993) -> None:
        self._host = host
        self._username = username
        self._password = password
        self._port = port

    async def allocate_mailbox(self, email: str) -> str:
        if email.lower() != self._username.lower():
            raise ValueError("IMAP adapter uses the configured existing mailbox")
        return email

    async def wait_message(self, filter: MailFilter, timeout_seconds: float) -> MailMessageSummary:
        deadline = asyncio.get_running_loop().time() + timeout_seconds
        while True:
            messages = await asyncio.to_thread(self._search, filter)
            if messages:
                return messages[-1]
            if asyncio.get_running_loop().time() >= deadline:
                raise TimeoutError("Mailbox message did not arrive before deadline")
            await asyncio.sleep(min(2.0, max(0.05, deadline - asyncio.get_running_loop().time())))

    async def read_message(self, message_id: str) -> bytes:
        return await asyncio.to_thread(self._read, message_id)

    async def extract_otp(self, message_id: str) -> str | None:
        _, _, otp = message_text(await self.read_message(message_id))
        return otp

    async def extract_links(self, message_id: str) -> tuple[str, ...]:
        _, links, _ = message_text(await self.read_message(message_id))
        return links

    async def delete(self, message_id: str) -> None:
        await asyncio.to_thread(self._delete, message_id)

    async def retain(self, message_id: str) -> None:
        return None

    def _connect(self) -> imaplib.IMAP4_SSL:
        client = imaplib.IMAP4_SSL(self._host, self._port)
        client.login(self._username, self._password)
        client.select("INBOX")
        return client

    def _search(self, filter: MailFilter) -> list[MailMessageSummary]:
        client = self._connect()
        try:
            _, values = client.search(None, "ALL")
            result = []
            for identifier in values[0].split():
                _, response = client.fetch(identifier.decode(), "(BODY.PEEK[HEADER.FIELDS (SUBJECT TO DATE)])")
                first = response[0]
                if not isinstance(first, tuple):
                    raise ValueError("Invalid IMAP header response")
                raw = first[1]
                if not isinstance(raw, bytes):
                    raise ValueError("IMAP header response is not bytes")
                message = BytesParser(policy=policy.default).parsebytes(raw)
                recipients = message.get_all("To", [])
                subject = message.get("Subject", "")
                if filter.recipient.lower() not in ",".join(recipients).lower():
                    continue
                if filter.subject_contains.lower() not in subject.lower():
                    continue
                result.append(MailMessageSummary(id=identifier.decode(), subject=subject, recipients=tuple(recipients)))
            return result
        finally:
            client.logout()

    def _read(self, message_id: str) -> bytes:
        client = self._connect()
        try:
            _, response = client.fetch(message_id, "(RFC822)")
            first = response[0]
            if not isinstance(first, tuple):
                raise ValueError("Invalid IMAP message response")
            payload = first[1]
            if not isinstance(payload, bytes):
                raise ValueError("IMAP message response is not bytes")
            return payload
        finally:
            client.logout()

    def _delete(self, message_id: str) -> None:
        client = self._connect()
        try:
            client.store(message_id, "+FLAGS", "\\Deleted")
            client.expunge()
        finally:
            client.logout()
