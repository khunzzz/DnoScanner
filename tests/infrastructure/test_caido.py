from __future__ import annotations

import json
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import ClassVar

import httpx
import pytest

from dnoscanner.application.caido import CaidoService
from dnoscanner.contracts.caido import CaidoFindingReceipt
from dnoscanner.domain.evidence import EvidenceRole
from dnoscanner.domain.execution import Action, ActionSpec
from dnoscanner.domain.finding import EvidenceUse, Finding
from dnoscanner.domain.ids import AssetId, EvidenceId, IntentId, new_id
from dnoscanner.infrastructure.caido.client import CaidoClient
from dnoscanner.infrastructure.http.executor import HttpReplayExecutor
from dnoscanner.infrastructure.http.transport import HttpxTransport
from dnoscanner.infrastructure.persistence.memory import InMemoryState, InMemoryUnitOfWork
from dnoscanner.ports.execution import ResolvedEndpoint
from dnoscanner.ports.http import HttpRequestData


def confirmed_finding(now: datetime) -> Finding:
    proof = EvidenceUse(EvidenceId(new_id()), EvidenceRole.PROOF)
    verification = EvidenceUse(EvidenceId(new_id()), EvidenceRole.VERIFICATION)
    finding = Finding.draft(
        new_id(),
        (AssetId(new_id()),),
        "object ownership",
        "authz",
        "account",
        "Cross-tenant object read",
        "Another tenant object was returned",
        "Enforce ownership",
        demonstrated_impact="Private object read",
        created_at=now,
    )
    return finding.submit((proof,), now).start_validation(now).confirm((proof, verification), "retested", now)


@pytest.mark.asyncio
async def test_caido_graphql_health_and_finding_export(now: datetime) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        payload = json.loads(request.content)
        if "query Viewer" in payload["query"]:
            return httpx.Response(200, json={"data": {"viewer": {"__typename": "ScriptUser", "id": "1"}}})
        return httpx.Response(
            200,
            json={"data": {"createFinding": {"error": None, "finding": {"id": "caido-1", "dedupeKey": "key"}}}},
        )

    client = CaidoClient(
        "http://caido.test:8080",
        proxy_url="http://caido.test:8080",
        token="private-pat",
        transport=httpx.MockTransport(handler),
    )
    health = await client.health()
    finding = confirmed_finding(now)
    receipt = await client.publish_finding("request-1", finding)

    assert health.connected and health.viewer_type == "ScriptUser"
    assert receipt.finding_id == finding.id
    assert receipt.caido_finding_id == "caido-1"
    assert all(request.headers["Authorization"] == "Bearer private-pat" for request in requests)
    finding_payload = json.loads(requests[1].content)
    assert finding_payload["variables"]["input"]["dedupeKey"] == f"dnoscanner:{finding.id}"
    assert finding_payload["variables"]["requestId"] == "request-1"


class FakeGateway:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Finding]] = []

    async def health(self):
        raise NotImplementedError

    async def publish_finding(self, request_id: str, finding: Finding) -> CaidoFindingReceipt:
        self.calls.append((request_id, finding))
        return CaidoFindingReceipt(
            finding_id=finding.id,
            caido_finding_id="caido-1",
            request_id=request_id,
            dedupe_key=f"dnoscanner:{finding.id}",
        )


@pytest.mark.asyncio
async def test_caido_service_enforces_workspace_and_confirmed_state(now: datetime, tmp_path: Path) -> None:
    state = InMemoryState()
    finding = confirmed_finding(now)
    workspace_id = new_id()
    async with InMemoryUnitOfWork(state) as uow:
        await uow.findings.add(workspace_id, finding)
        await uow.commit()
    gateway = FakeGateway()
    service = CaidoService(lambda: InMemoryUnitOfWork(state), gateway)

    receipt = await service.export_finding(workspace_id, finding.engagement_id, finding.id, "request-1")

    assert receipt.request_id == "request-1"
    assert len(gateway.calls) == 1
    with pytest.raises(ValueError, match="request ID"):
        await service.export_finding(workspace_id, finding.engagement_id, finding.id, "")
    unconfirmed = Finding.draft(
        finding.engagement_id,
        finding.asset_ids,
        "another root",
        "authz",
        "account",
        "Unconfirmed",
        "Candidate only",
        "Verify ownership",
        created_at=now,
    )
    async with InMemoryUnitOfWork(state) as uow:
        await uow.findings.add(workspace_id, unconfirmed)
        await uow.commit()
    with pytest.raises(ValueError, match="confirmed"):
        await service.export_finding(workspace_id, finding.engagement_id, unconfirmed.id, "request-1")


class ProxyHandler(BaseHTTPRequestHandler):
    requests: ClassVar[list[tuple[str, str]]] = []

    def do_GET(self) -> None:
        type(self).requests.append((self.path, self.headers.get("Host", "")))
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, format: str, *args: object) -> None:
        return


@pytest.mark.asyncio
async def test_caido_proxy_receives_absolute_request_without_target_connection() -> None:
    ProxyHandler.requests = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), ProxyHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        response = await HttpxTransport(proxy_url=f"http://127.0.0.1:{server.server_port}").send(
            HttpRequestData(method="GET", url="http://example.test/private"),
            ResolvedEndpoint(ip="192.0.2.1", port=80, family=2),
            timeout_seconds=2,
            max_response_bytes=1024,
        )
    finally:
        server.shutdown()
        thread.join()
        server.server_close()

    assert response.status_code == 200
    assert ProxyHandler.requests == [("http://example.test/private", "example.test")]


def test_caido_correlation_ids_replace_untrusted_headers(now: datetime) -> None:
    action = Action.create(
        new_id(),
        IntentId(new_id()),
        ActionSpec.create("http.request", "https://example.com", {}),
        created_at=now,
    )
    request = HttpRequestData(
        method="GET",
        url="https://example.com",
        headers=(("X-DnoScanner-Action-ID", "forged"),),
    )

    correlated = HttpReplayExecutor._with_correlation(request, action)

    assert correlated.headers == (
        ("X-DnoScanner-Action-ID", str(action.id)),
        ("X-DnoScanner-Engagement-ID", str(action.engagement_id)),
    )
