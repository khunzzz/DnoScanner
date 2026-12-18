from __future__ import annotations

import httpx
import pytest

from dnoscanner.contracts.mailbox import MailFilter
from dnoscanner.infrastructure.mailbox.mailpit import MailpitProvider
from dnoscanner.infrastructure.mailbox.parsing import message_text


def test_mime_parser_extracts_otp_and_links_without_html_workflow() -> None:
    raw = (
        b"From: test@example.com\r\nTo: user@example.com\r\nSubject: Confirm\r\n"
        b"Content-Type: text/html; charset=utf-8\r\n\r\n"
        b'<html><body>Your code is <b>123456</b>. <a href="https://example.com/confirm">Confirm</a></body></html>'
    )

    text, links, otp = message_text(raw)

    assert otp == "123456"
    assert links == ("https://example.com/confirm",)
    assert "Your code is" in text


@pytest.mark.asyncio
async def test_mailpit_wait_and_parse_message() -> None:
    raw = (
        b"From: test@example.com\r\nTo: user@example.com\r\nSubject: OTP\r\n"
        b"Content-Type: text/plain\r\n\r\nYour code: 654321"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/messages":
            return httpx.Response(
                200,
                json={
                    "messages": [
                        {
                            "ID": "message-1",
                            "Subject": "OTP",
                            "To": [{"Address": "user@example.com"}],
                        }
                    ]
                },
            )
        if request.method == "DELETE":
            return httpx.Response(200)
        assert request.url.path == "/api/v1/message/message-1/raw"
        return httpx.Response(200, content=raw)

    provider = MailpitProvider("http://mailpit.local", transport=httpx.MockTransport(handler))
    message = await provider.wait_message(MailFilter(recipient="user@example.com", subject_contains="otp"), 1)

    assert message.id == "message-1"
    assert await provider.extract_otp(message.id) == "654321"
    await provider.delete(message.id)
