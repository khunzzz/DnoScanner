from __future__ import annotations

import ipaddress
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import make_conninfo

from dnoscanner.domain.engagement import Origin, Scope
from dnoscanner.domain.ids import AssetId, EngagementId, EvidenceId, WorkspaceId, new_id


@pytest.fixture(autouse=True, scope="session")
def temporal_download_directories() -> None:
    for directory in (".tmp/temporal-test-server", ".tmp/temporal-dev-server"):
        Path(directory).mkdir(parents=True, exist_ok=True)


@pytest.fixture
def now() -> datetime:
    return datetime(2026, 1, 1, 12, 0, tzinfo=UTC)


@pytest.fixture
def workspace_id() -> WorkspaceId:
    return WorkspaceId(new_id())


@pytest.fixture
def engagement_id() -> EngagementId:
    return EngagementId(new_id())


@pytest.fixture
def asset_id() -> AssetId:
    return AssetId(new_id())


@pytest.fixture
def evidence_id() -> EvidenceId:
    return EvidenceId(new_id())


@pytest.fixture
def scope(now: datetime) -> Scope:
    return Scope(
        version=1,
        authorization_confirmed=True,
        origins=(Origin.parse("https://example.com"),),
        tcp_targets=(),
        networks=(ipaddress.ip_network("192.0.2.0/24"),),
        expires_at=now + timedelta(days=1),
    )


@pytest.fixture
def test_database_dsn() -> str:
    base_dsn = os.getenv(
        "DNOSCANNER_TEST_DATABASE_DSN",
        "postgresql://dnoscanner:dnoscanner@127.0.0.1:55433/dnoscanner",
    )
    database = f"dnoscanner_test_{uuid4().hex}"
    with psycopg.connect(base_dsn, autocommit=True) as connection:
        connection.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
    test_dsn = make_conninfo(base_dsn, dbname=database)
    try:
        yield test_dsn
    finally:
        with psycopg.connect(base_dsn, autocommit=True) as connection:
            connection.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(database)))
