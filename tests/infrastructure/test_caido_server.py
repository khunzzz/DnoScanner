from __future__ import annotations

import asyncio
import os
import socket
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from dnoscanner.infrastructure.caido.client import CaidoClient, CaidoError
from dnoscanner.infrastructure.http.transport import HttpxTransport
from dnoscanner.ports.execution import ResolvedEndpoint
from dnoscanner.ports.http import HttpRequestData
from tests.factories import confirmed_finding

pytestmark = [pytest.mark.integration, pytest.mark.caido]


class TargetHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, format: str, *args: object) -> None:
        return


@pytest.mark.asyncio
async def test_real_caido_proxy_health_and_finding_export(now: datetime, tmp_path: Path) -> None:
    executable = os.getenv("DNOSCANNER_CAIDO_TEST_BINARY")
    if not executable:
        pytest.skip("Set DNOSCANNER_CAIDO_TEST_BINARY to the official Caido CLI")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    endpoint = f"http://127.0.0.1:{port}"
    process = await asyncio.create_subprocess_exec(
        executable,
        "--listen",
        f"127.0.0.1:{port}",
        "--allow-guests",
        "--no-open",
        "--no-sync",
        "--no-logging",
        "--data-path",
        str(tmp_path / "caido"),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )
    target = ThreadingHTTPServer(("127.0.0.1", 0), TargetHandler)
    thread = threading.Thread(target=target.serve_forever, daemon=True)
    thread.start()
    client = CaidoClient(endpoint, proxy_url=endpoint, timeout_seconds=1)
    try:
        for _ in range(100):
            try:
                await client.login_as_guest()
                await client.create_temporary_project("dnoscanner-integration")
                health = await client.health()
                break
            except CaidoError:
                if process.returncode is not None:
                    pytest.fail("Caido server exited during startup")
                await asyncio.sleep(0.1)
        else:
            pytest.fail("Caido server did not become ready")

        assert health.connected
        response = await HttpxTransport(proxy_url=endpoint).send(
            HttpRequestData(method="GET", url=f"http://127.0.0.1:{target.server_port}/real"),
            ResolvedEndpoint(ip="127.0.0.1", port=target.server_port, family=2),
            timeout_seconds=5,
            max_response_bytes=65_536,
        )
        assert response.status_code == 200
        request_id = await client.find_request_id("127.0.0.1", "/real")
        assert request_id is not None
        finding = confirmed_finding(now)
        receipt = await client.publish_finding(request_id, finding)

        assert receipt.request_id == request_id
        assert receipt.caido_finding_id
    finally:
        target.shutdown()
        thread.join()
        target.server_close()
        if process.returncode is None:
            process.terminate()
            try:
                await asyncio.wait_for(process.wait(), timeout=5)
            except TimeoutError:
                process.kill()
                await process.wait()
