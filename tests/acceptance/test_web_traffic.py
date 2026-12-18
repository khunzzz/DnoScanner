from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
import pytest_asyncio
from click.testing import CliRunner
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from dnoscanner.cli import cli
from dnoscanner.composition import build_web_core
from dnoscanner.contracts.traffic import ReplayMode
from dnoscanner.domain.budget import Usage
from dnoscanner.domain.coverage import CoverageState
from dnoscanner.domain.engagement import Goal, Origin, Scope
from dnoscanner.domain.ledger import ExecutionState
from dnoscanner.infrastructure.artifacts.local import LocalArtifactStore
from dnoscanner.infrastructure.http.transport import HttpxTransport
from dnoscanner.infrastructure.postgres.migrator import PostgresMigrator
from dnoscanner.infrastructure.postgres.repository import PostgresUnitOfWork, PostgresUnitOfWorkFactory
from dnoscanner.infrastructure.rate_limits.postgres import PostgresRequestGate
from dnoscanner.infrastructure.secrets.local import LocalSecretVault
from dnoscanner.infrastructure.sessions.static import StaticSessionStrategy
from dnoscanner.infrastructure.temporal.workflows import IntentWorkflow
from dnoscanner.ports.clock import SystemClock
from dnoscanner.ports.sessions import SessionUpdate, SessionValidation
from dnoscanner.settings import get_settings
from tests.infrastructure.test_temporal_workflows import wait_for_approval

pytestmark = pytest.mark.integration
DSN = os.getenv(
    "DNOSCANNER_TEST_DATABASE_DSN",
    "postgresql://dnoscanner:dnoscanner@127.0.0.1:55433/dnoscanner",
)


class LabHandler(BaseHTTPRequestHandler):
    calls = 0
    effects = 0

    def _handle(self) -> None:
        type(self).calls += 1
        if self.headers.get("Authorization") != "Bearer new-token":
            status = 401
            body = b"authentication required"
        elif self.command == "POST":
            type(self).effects += 1
            status = 200
            body = b"changed"
        else:
            status = 200
            body = b"private object"
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Target-Build", "build-1")
        self.end_headers()
        self.wfile.write(body)

    do_GET = _handle
    do_POST = _handle

    def log_message(self, format: str, *args: object) -> None:
        return


class RefreshingStaticStrategy(StaticSessionStrategy):
    def __init__(self, vault: LocalSecretVault) -> None:
        self.vault = vault
        self.calls = 0

    async def validate(self, session) -> SessionValidation:
        return SessionValidation(valid=True)

    async def refresh(self, session) -> SessionUpdate:
        self.calls += 1
        refs = tuple([await self.vault.rotate(ref, b"Bearer new-token") for ref in session.secret_refs])
        return SessionUpdate(secret_refs=refs, credentials=session.credentials)


@pytest.fixture(scope="module")
def lab_server():
    LabHandler.calls = 0
    LabHandler.effects = 0
    server = ThreadingHTTPServer(("127.0.0.1", 0), LabHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


@pytest.fixture(scope="module", autouse=True)
def migrated_schema() -> None:
    asyncio.run(PostgresMigrator(DSN).apply())

    async def clean() -> None:
        async with await psycopg.AsyncConnection.connect(DSN) as connection:
            await connection.execute(
                "TRUNCATE request_gates, request_gate_totals, outbox, inbox, domain_events, domain_aggregates, domain_graphs RESTART IDENTITY CASCADE"
            )

    asyncio.run(clean())


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def temporal_environment():
    environment = await WorkflowEnvironment.start_time_skipping(
        data_converter=pydantic_data_converter,
        download_dest_dir=".tmp/temporal-test-server",
    )
    yield environment
    await environment.shutdown()


def make_har(origin: Origin) -> bytes:
    def entry(method: str, path: str, host_origin: str | None = None):
        return {
            "startedDateTime": "2026-01-01T11:59:00Z",
            "time": 1,
            "request": {
                "method": method,
                "url": f"{host_origin or origin.key}{path}",
                "headers": [{"name": "Authorization", "value": "Bearer old-token"}],
                "queryString": [],
                "cookies": [],
            },
            "response": {
                "status": 200,
                "statusText": "OK",
                "headers": [],
                "cookies": [],
                "content": {"mimeType": "text/plain", "text": "historical"},
                "redirectURL": "",
            },
        }

    return json.dumps(
        {
            "log": {
                "version": "1.2",
                "entries": [
                    entry("GET", "/private"),
                    entry("POST", "/change"),
                    entry("GET", "/outside", "https://other.example"),
                ],
            }
        }
    ).encode()


@pytest.mark.asyncio(loop_scope="module")
async def test_web_traffic_acceptance(
    temporal_environment: WorkflowEnvironment,
    lab_server: ThreadingHTTPServer,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    origin = Origin.parse(f"http://127.0.0.1:{lab_server.server_port}")
    scope = Scope(
        version=1,
        authorization_confirmed=True,
        origins=(origin,),
        tcp_targets=(),
        networks=(ipaddress.ip_network("127.0.0.0/8"),),
    )
    clock = SystemClock()
    vault = LocalSecretVault(tmp_path / "vault")
    strategy = RefreshingStaticStrategy(vault)
    core = build_web_core(
        PostgresUnitOfWorkFactory(DSN),
        LocalArtifactStore(tmp_path / "artifacts"),
        vault,
        clock,
        PostgresRequestGate(DSN),
        HttpxTransport(),
        strategies=(strategy,),
    )
    workspace = await core.engagements.create_workspace("client", actor="operator", correlation_id=uuid4())
    engagement = await core.engagements.create_engagement(
        workspace.id,
        "lab",
        scope,
        (Goal.create("Fresh web evidence", "Replay imported endpoints"),),
        actor="operator",
        correlation_id=uuid4(),
    )
    engagement = await core.engagements.mark_ready(
        workspace.id, engagement.id, engagement.version, actor="operator", correlation_id=uuid4()
    )
    engagement = await core.engagements.start(
        workspace.id, engagement.id, engagement.version, actor="operator", correlation_id=uuid4()
    )
    budget = await core.actions.create_budget(
        workspace.id, engagement.id, Usage(requests=10), actor="operator", correlation_id=uuid4()
    )

    har_path = tmp_path / "lab.har"
    har_path.write_bytes(make_har(origin))
    monkeypatch.setenv("DNOSCANNER_DATABASE__DSN", DSN)
    monkeypatch.setenv("DNOSCANNER_ARTIFACT_ROOT", str(tmp_path / "artifacts"))
    monkeypatch.setenv("DNOSCANNER_VAULT_ROOT", str(tmp_path / "vault"))
    get_settings.cache_clear()

    def import_har():
        return CliRunner().invoke(
            cli,
            [
                "--workspace",
                str(workspace.id),
                "--engagement",
                str(engagement.id),
                "--json",
                "har",
                "import",
                str(har_path),
                "--role",
                "user_a",
            ],
        )

    imported = await asyncio.to_thread(import_har)
    assert imported.exit_code == 0, imported.output
    import_output = json.loads(imported.output)
    assert import_output["imported_entries"] == 2
    assert import_output["out_of_scope_entries"] == 1
    template_ids = import_output["receipt"]["request_template_ids"]
    assert len(template_ids) == 2

    task_queue = f"web-acceptance-{uuid4()}"
    async with Worker(
        temporal_environment.client,
        task_queue=task_queue,
        workflows=list(core.workflows()),
        activities=list(core.activity_handlers()),
    ):
        assert core.replay is not None
        get_submission = await core.replay.create(
            workspace.id,
            engagement.id,
            template_ids[0],
            budget.id,
            role="user_a",
            replay_mode=ReplayMode.PROOF,
            idempotency_key="acceptance-get",
        )
        get_handle = await temporal_environment.client.start_workflow(
            IntentWorkflow.run,
            get_submission.input,
            id=get_submission.workflow_id,
            task_queue=task_queue,
        )
        get_result = await get_handle.result()
        assert get_result.state == ExecutionState.SUCCEEDED
        assert LabHandler.calls == 2
        assert strategy.calls == 1

        duplicate = await core.replay.create(
            workspace.id,
            engagement.id,
            template_ids[0],
            budget.id,
            role="user_a",
            replay_mode=ReplayMode.PROOF,
            idempotency_key="acceptance-get",
        )
        assert duplicate.duplicate and duplicate.input.action.id == get_submission.input.action.id

        post_submission = await core.replay.create(
            workspace.id,
            engagement.id,
            template_ids[1],
            budget.id,
            role="user_a",
            replay_mode=ReplayMode.PROOF,
            idempotency_key="acceptance-post",
        )
        post_handle = await temporal_environment.client.start_workflow(
            IntentWorkflow.run,
            post_submission.input,
            id=post_submission.workflow_id,
            task_queue=task_queue,
        )
        await wait_for_approval(post_handle)
        assert LabHandler.effects == 0
        await post_handle.execute_update(IntentWorkflow.approve, "operator")
        post_result = await post_handle.result()
        assert post_result.state == ExecutionState.SUCCEEDED
        assert LabHandler.effects == 1
        history = await post_handle.fetch_history()
        assert "old-token" not in str(history.events) and "new-token" not in str(history.events)

    assert core.traffic is not None
    exchanges = await core.traffic.list(workspace.id, engagement.id, role="user_a")
    assert sorted(exchange.status_code for exchange in exchanges if exchange.status_code is not None) == [200, 200, 401]
    async with PostgresUnitOfWork(DSN) as uow:
        coverage = await uow.coverage.list(workspace.id, engagement.id)
        assert all(item.state == CoverageState.COVERED for item in coverage)
        assert await uow.request_templates.get(uuid4(), template_ids[0]) is None
        events = await uow.events.list(workspace.id, engagement.id)
        assert all(b"old-token" not in event.to_canonical_bytes() for event in events)
        assert all(b"new-token" not in event.to_canonical_bytes() for event in events)
        await uow.commit()

    def follow():
        return CliRunner().invoke(
            cli,
            [
                "--workspace",
                str(workspace.id),
                "--engagement",
                str(engagement.id),
                "--json",
                "traffic",
                "follow",
                "--role",
                "user_a",
                "--once",
            ],
        )

    followed = await asyncio.to_thread(follow)
    assert followed.exit_code == 0, followed.output
    assert len(followed.output.strip().splitlines()) == 3
    assert "old-token" not in followed.output and "new-token" not in followed.output
    get_settings.cache_clear()
