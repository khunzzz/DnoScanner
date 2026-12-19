from __future__ import annotations

import ipaddress
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from dnoscanner.contracts.mailbox import MailChallenge
from dnoscanner.contracts.registration import RegistrationRequest, RegistrationSelectors
from dnoscanner.domain.engagement import Origin, Scope
from dnoscanner.infrastructure.browser.playwright import PlaywrightBrowserEngine

pytestmark = [pytest.mark.integration, pytest.mark.browser]


class RegistrationHandler(BaseHTTPRequestHandler):
    completed = False

    def do_GET(self) -> None:
        self._respond(
            b"<html><form method='post' action='/register'>"
            b"<input type='email' name='email'><input type='password' name='password'>"
            b"<button type='submit'>Register</button></form></html>"
        )

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length).decode()
        if self.path == "/register":
            self._respond(
                b"<html><form method='post' action='/otp'><input name='otp'>"
                b"<button type='submit'>Confirm</button></form></html>"
            )
            return
        if self.path == "/otp" and "123456" in body:
            type(self).completed = True
            self._respond(
                b"<html><div id='registered'>Registered</div></html>", cookie="session=registered-secret; Path=/"
            )
            return
        self._respond(b"invalid", status=403)

    def _respond(self, payload: bytes, *, status: int = 200, cookie: str | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(payload)))
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: object) -> None:
        return


@pytest.mark.asyncio
async def test_playwright_registration_with_email_otp() -> None:
    RegistrationHandler.completed = False
    server = ThreadingHTTPServer(("127.0.0.1", 0), RegistrationHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        origin = Origin.parse(f"http://127.0.0.1:{server.server_port}")
        scope = Scope(
            version=1,
            authorization_confirmed=True,
            origins=(origin,),
            tcp_targets=(),
            networks=(ipaddress.ip_network("127.0.0.0/8"),),
        )

        async def challenge() -> MailChallenge:
            return MailChallenge(otp="123456")

        result = await PlaywrightBrowserEngine().register(
            RegistrationRequest(
                url=f"{origin.key}/register",
                role="user_a",
                email="user@test.local",
                password="test-password",
                scope=scope,
                selectors=RegistrationSelectors(success="#registered"),
                timeout_seconds=30,
            ),
            challenge,
        )

        assert result.success
        assert RegistrationHandler.completed
        assert result.capture.screenshot.startswith(b"\x89PNG")
        assert b"registered" in result.capture.dom
        assert any(
            cookie["name"] == "session" and cookie["value"] == "registered-secret"
            for cookie in result.storage_state["cookies"]
        )
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
