from __future__ import annotations

import ipaddress
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from uuid import uuid4

import pytest

from dnoscanner.contracts.browser import BrowserCaptureRequest
from dnoscanner.domain.engagement import Origin, Scope
from dnoscanner.infrastructure.browser.playwright import PlaywrightBrowserEngine

pytestmark = [pytest.mark.integration, pytest.mark.browser]


class BrowserLabHandler(BaseHTTPRequestHandler):
    calls = 0
    outside_port = 0

    def do_GET(self) -> None:
        type(self).calls += 1
        body = f"""<!doctype html><html><head><title>Account</title></head>
        <body><div id="session"></div><img src="http://127.0.0.1:{type(self).outside_port}/pixel.png">
        <a href="/account?from=nav">Account</a>
        <form action="/login" method="post"><input name="email"><input name="password" type="password"></form>
        <script>document.getElementById("session").textContent=document.cookie; console.log(document.cookie);</script>
        </body></html>""".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Target-Build", "browser-build-1")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        return


@pytest.mark.asyncio
async def test_playwright_capture_is_scoped_and_collects_evidence() -> None:
    BrowserLabHandler.calls = 0
    server = ThreadingHTTPServer(("127.0.0.1", 0), BrowserLabHandler)
    outside = ThreadingHTTPServer(("127.0.0.1", 0), BrowserLabHandler)
    BrowserLabHandler.outside_port = outside.server_port
    outside_thread = threading.Thread(target=outside.serve_forever, daemon=True)
    main_thread = threading.Thread(target=server.serve_forever, daemon=True)
    outside_thread.start()
    main_thread.start()
    try:
        origin = Origin.parse(f"http://127.0.0.1:{server.server_port}")
        scope = Scope(
            version=1,
            authorization_confirmed=True,
            origins=(origin,),
            tcp_targets=(),
            networks=(ipaddress.ip_network("127.0.0.0/8"),),
        )
        capture = await PlaywrightBrowserEngine().capture(
            BrowserCaptureRequest(
                workspace_id=uuid4(),
                engagement_id=uuid4(),
                url=f"{origin.key}/account",
                role="user_a",
                scope=scope,
                storage_state={
                    "cookies": [
                        {
                            "name": "session",
                            "value": "real-browser-secret",
                            "domain": "127.0.0.1",
                            "path": "/",
                        }
                    ],
                    "origins": [],
                },
                trace=True,
                max_requests=10,
            )
        )

        assert capture.status_code == 200
        assert capture.screenshot.startswith(b"\x89PNG")
        assert b"real-browser-secret" in capture.dom
        assert any("real-browser-secret" in item.text for item in capture.console)
        assert capture.trace is not None and capture.trace.startswith(b"PK")
        assert capture.target_build == "browser-build-1"
        assert capture.request_count == 1
        assert capture.links == (f"{origin.key}/account?from=nav",)
        assert capture.forms[0].action == f"{origin.key}/login"
        assert capture.forms[0].fields == ("email", "password")
        assert BrowserLabHandler.calls == 1
    finally:
        server.shutdown()
        outside.shutdown()
        main_thread.join()
        outside_thread.join()
        server.server_close()
        outside.server_close()
