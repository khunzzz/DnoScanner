from __future__ import annotations

import asyncio
import io
import json
import zipfile
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import psycopg
import pytest
import pytest_asyncio
from psycopg import sql
from psycopg.conninfo import make_conninfo
from pydantic import BaseModel
from temporalio import activity, workflow
from temporalio.client import Client
from temporalio.contrib.pydantic import pydantic_data_converter
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from dnoscanner.application.backup import BackupError, BackupService
from dnoscanner.application.evidence import EvidenceService
from dnoscanner.contracts.events import EventEnvelope
from dnoscanner.domain.engagement import Engagement, Goal, Scope, Workspace
from dnoscanner.domain.evidence import EvidenceRole
from dnoscanner.domain.ids import ArtifactId, EngagementId, EvidenceId, WorkspaceId
from dnoscanner.infrastructure.artifacts.local import LocalArtifactStore
from dnoscanner.infrastructure.postgres.backup import PostgresBackupStore
from dnoscanner.infrastructure.postgres.migrator import PostgresMigrator
from dnoscanner.infrastructure.postgres.repository import PostgresUnitOfWork, PostgresUnitOfWorkFactory

pytestmark = [pytest.mark.integration, pytest.mark.postgres, pytest.mark.temporal]


class FixedClock:
    def __init__(self, now: datetime) -> None:
        self.value = now

    def now(self) -> datetime:
        return self.value


@pytest.fixture
def clean_database(test_database_dsn: str) -> Iterator[str]:
    name = f"restore_{uuid4().hex}"
    with psycopg.connect(test_database_dsn, autocommit=True) as connection:
        connection.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    dsn = make_conninfo(test_database_dsn, dbname=name)
    try:
        yield dsn
    finally:
        with psycopg.connect(test_database_dsn, autocommit=True) as connection:
            connection.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


def future_schema(payload: bytes) -> bytes:
    source = zipfile.ZipFile(io.BytesIO(payload))
    manifest = json.loads(source.read("manifest.json"))
    manifest["schema_version"] = 2
    target = io.BytesIO()
    with zipfile.ZipFile(target, "w") as archive:
        archive.writestr("manifest.json", json.dumps(manifest))
        archive.writestr("payload.bin", source.read("payload.bin"))
    source.close()
    return target.getvalue()


@pytest.mark.asyncio
async def test_backup_restores_clean_postgres_environment_and_rejects_faults(
    test_database_dsn: str,
    clean_database: str,
    scope: Scope,
    now: datetime,
    tmp_path: Path,
) -> None:
    await PostgresMigrator(test_database_dsn).apply()
    source_factory = PostgresUnitOfWorkFactory(test_database_dsn)
    artifacts = LocalArtifactStore(tmp_path / "source-artifacts")
    workspace = Workspace.create("client")
    engagement = (
        Engagement.create(workspace.id, "shop", scope, created_at=now)
        .with_goals((Goal.create("restore", "domain and evidence"),), now)
        .mark_ready(now)
        .start(now)
    )
    async with source_factory() as uow:
        await uow.workspaces.add(workspace.id, workspace)
        await uow.engagements.add(workspace.id, engagement)
        await uow.commit()
    evidence = await EvidenceService(source_factory, artifacts, FixedClock(now)).capture(
        workspace.id,
        engagement.id,
        b"restore-evidence",
        "text/plain",
        "proof",
        EvidenceRole.PROOF,
        "test",
        source_action_id=None,
        asset_ids=(),
        scope_version=1,
        target_build="build-1",
        session_version="1",
        actor="operator",
        correlation_id=uuid4(),
    )
    key = b"k" * 32
    source = BackupService(source_factory, PostgresBackupStore(test_database_dsn), artifacts, FixedClock(now))

    async def writer() -> None:
        while True:
            event_id = uuid4()
            async with source_factory() as uow:
                await uow.events.append(
                    workspace.id,
                    EventEnvelope.create(
                        event_type="backup.writer_active",
                        schema_version=1,
                        occurred_at=now,
                        workspace_id=workspace.id,
                        aggregate_type="backup_writer",
                        aggregate_id=event_id,
                        aggregate_version=1,
                        actor="test",
                        correlation_id=event_id,
                    ),
                )
                await uow.commit()
            await asyncio.sleep(0.001)

    writer_task = asyncio.create_task(writer())
    try:
        await asyncio.sleep(0.01)
        created = await source.create(workspace.id, key=key)
    finally:
        writer_task.cancel()
        await asyncio.gather(writer_task, return_exceptions=True)
    inspected = await source.inspect(created.payload)
    verified = await source.verify(created.payload, key)

    assert inspected.backup_id == created.manifest.backup_id
    assert verified.valid and verified.artifact_count == 1
    with pytest.raises(BackupError, match="key or payload"):
        await source.verify(created.payload, b"x" * 32)
    corrupted = bytearray(created.payload)
    corrupted[len(corrupted) // 2] ^= 1
    with pytest.raises(BackupError):
        await source.verify(bytes(corrupted), key)
    with pytest.raises(BackupError):
        await source.inspect(future_schema(created.payload))

    await PostgresMigrator(clean_database).apply()
    restored_artifacts = LocalArtifactStore(tmp_path / "restored-artifacts")
    target_factory = PostgresUnitOfWorkFactory(clean_database)
    target = BackupService(target_factory, PostgresBackupStore(clean_database), restored_artifacts, FixedClock(now))
    restored = await target.restore(created.payload, key, actor="operator", correlation_id=uuid4())

    assert restored.workspace_id == workspace.id and restored.aggregate_count >= 2
    async with PostgresUnitOfWork(clean_database) as uow:
        assert await uow.workspaces.get(workspace.id, workspace.id) == workspace
        assert await uow.engagements.get(workspace.id, engagement.id) == engagement
        assert await uow.evidence.get(workspace.id, evidence.id) == evidence
        events = await uow.events.list(workspace.id)
        before_events = len(events)
        assert any(item.event_type == "backup.restored" for item in events)
        await uow.commit()
    assert await restored_artifacts.get(evidence.artifact) == b"restore-evidence"

    before = restored.aggregate_count
    with pytest.raises(ValueError, match="not empty"):
        await target.restore(created.payload, key, actor="operator", correlation_id=uuid4())
    async with PostgresUnitOfWork(clean_database) as uow:
        assert len(await uow.engagements.list(workspace.id, engagement.id)) == 1
        assert len(await uow.events.list(workspace.id)) == before_events
        await uow.commit()
    assert restored.aggregate_count == before


@pytest.mark.asyncio
async def test_restore_rejects_wrong_vault_key_before_domain_mutation(
    test_database_dsn: str,
    clean_database: str,
    now: datetime,
    tmp_path: Path,
) -> None:
    await PostgresMigrator(test_database_dsn).apply()
    await PostgresMigrator(clean_database).apply()
    workspace = Workspace.create("client")
    source_factory = PostgresUnitOfWorkFactory(test_database_dsn)
    async with source_factory() as uow:
        await uow.workspaces.add(workspace.id, workspace)
        await uow.commit()

    class VaultMetadata:
        def __init__(self, fingerprint: str) -> None:
            self.fingerprint = fingerprint

        def backup_key_fingerprint(self) -> str:
            return self.fingerprint

    source = BackupService(
        source_factory,
        PostgresBackupStore(test_database_dsn),
        LocalArtifactStore(tmp_path / "source"),
        FixedClock(now),
        vault=VaultMetadata("a" * 64),
    )
    created = await source.create(workspace.id, key=b"v" * 32)
    target = BackupService(
        PostgresUnitOfWorkFactory(clean_database),
        PostgresBackupStore(clean_database),
        LocalArtifactStore(tmp_path / "target"),
        FixedClock(now),
        vault=VaultMetadata("b" * 64),
    )

    with pytest.raises(BackupError, match="Vault key"):
        await target.restore(created.payload, b"v" * 32, actor="operator", correlation_id=uuid4())
    async with PostgresUnitOfWork(clean_database) as uow:
        assert await uow.workspaces.get(workspace.id, workspace.id) is None
        await uow.commit()


class DrillInput(BaseModel):
    workspace_id: UUID
    engagement_id: UUID
    evidence_id: UUID
    artifact_id: UUID


class DrillActivities:
    def __init__(
        self, factory: PostgresUnitOfWorkFactory, artifacts: LocalArtifactStore, now: datetime, counter
    ) -> None:
        self.factory = factory
        self.evidence = EvidenceService(factory, artifacts, FixedClock(now))
        self.counter = counter

    @activity.defn
    async def effect(self, input: DrillInput) -> str:
        self.counter.calls += 1
        evidence = await self.evidence.capture(
            WorkspaceId(input.workspace_id),
            EngagementId(input.engagement_id),
            b"workflow-side-effect",
            "text/plain",
            "proof",
            EvidenceRole.PROOF,
            "temporal.restore-drill",
            source_action_id=None,
            asset_ids=(),
            scope_version=1,
            target_build="build-1",
            session_version="1",
            evidence_id=EvidenceId(input.evidence_id),
            artifact_id=ArtifactId(input.artifact_id),
            actor="workflow",
            correlation_id=uuid4(),
        )
        return str(evidence.id)

    @activity.defn
    async def verify(self, input: DrillInput) -> str:
        async with self.factory() as uow:
            evidence = await uow.evidence.get(WorkspaceId(input.workspace_id), EvidenceId(input.evidence_id))
            await uow.commit()
        if evidence is None:
            raise RuntimeError("Restored workflow evidence is missing")
        return str(evidence.id)


@workflow.defn(sandboxed=False)
class RestoreDrillWorkflow:
    def __init__(self) -> None:
        self.resumed = False

    @workflow.run
    async def run(self, input: DrillInput) -> str:
        await workflow.execute_activity(DrillActivities.effect, input, start_to_close_timeout=timedelta(seconds=10))
        await workflow.wait_condition(lambda: self.resumed)
        return await workflow.execute_activity(
            DrillActivities.verify, input, start_to_close_timeout=timedelta(seconds=10)
        )

    @workflow.signal
    def resume(self) -> None:
        self.resumed = True


@pytest_asyncio.fixture
async def temporal_environment():
    environment = await WorkflowEnvironment.start_local(
        data_converter=pydantic_data_converter,
        download_dest_dir=".tmp/temporal-test-server",
    )
    yield environment
    await environment.shutdown()


@pytest.mark.asyncio
async def test_temporal_workflow_continues_after_restore_without_repeating_effect(
    temporal_environment: WorkflowEnvironment,
    test_database_dsn: str,
    clean_database: str,
    scope: Scope,
    now: datetime,
    tmp_path: Path,
) -> None:
    await PostgresMigrator(test_database_dsn).apply()
    source_factory = PostgresUnitOfWorkFactory(test_database_dsn)
    workspace = Workspace.create("client")
    engagement = Engagement.create(workspace.id, "shop", scope, created_at=now)
    async with source_factory() as uow:
        await uow.workspaces.add(workspace.id, workspace)
        await uow.engagements.add(workspace.id, engagement)
        await uow.commit()
    input = DrillInput(
        workspace_id=workspace.id,
        engagement_id=engagement.id,
        evidence_id=uuid4(),
        artifact_id=uuid4(),
    )

    class Counter:
        calls = 0

    counter = Counter()
    source_activities = DrillActivities(source_factory, LocalArtifactStore(tmp_path / "workflow-source"), now, counter)
    source_backup = BackupService(
        source_factory,
        PostgresBackupStore(test_database_dsn),
        LocalArtifactStore(tmp_path / "workflow-source"),
        FixedClock(now),
    )
    key = b"t" * 32
    task_queue = f"restore-{uuid4().hex}"
    async with Worker(
        temporal_environment.client,
        task_queue=task_queue,
        workflows=[RestoreDrillWorkflow],
        activities=[source_activities.effect, source_activities.verify],
    ):
        handle = await temporal_environment.client.start_workflow(
            RestoreDrillWorkflow.run,
            input,
            id=f"restore-{uuid4().hex}",
            task_queue=task_queue,
        )
        deadline = asyncio.get_running_loop().time() + 10
        while True:
            async with source_factory() as uow:
                persisted = await uow.evidence.get(workspace.id, EvidenceId(input.evidence_id))
                await uow.commit()
            if persisted is not None:
                break
            if asyncio.get_running_loop().time() >= deadline:
                raise TimeoutError("Temporal drill effect was not persisted")
            await asyncio.sleep(0.01)
        created = await source_backup.create(workspace.id, key=key)

    await PostgresMigrator(clean_database).apply()
    target_factory = PostgresUnitOfWorkFactory(clean_database)
    restored_artifacts = LocalArtifactStore(tmp_path / "workflow-target")
    target_backup = BackupService(
        target_factory, PostgresBackupStore(clean_database), restored_artifacts, FixedClock(now)
    )
    await target_backup.restore(created.payload, key, actor="operator", correlation_id=uuid4())
    target_activities = DrillActivities(target_factory, restored_artifacts, now, counter)
    target_client = await Client.connect(
        temporal_environment.client.service_client.config.target_host,
        namespace="default",
        data_converter=pydantic_data_converter,
    )
    handle = target_client.get_workflow_handle(handle.id)
    async with Worker(
        target_client,
        task_queue=task_queue,
        workflows=[RestoreDrillWorkflow],
        activities=[target_activities.effect, target_activities.verify],
    ):
        await handle.signal(RestoreDrillWorkflow.resume)
        result = await asyncio.wait_for(handle.result(), timeout=10)

    assert result == str(input.evidence_id)
    assert counter.calls == 1
    assert await restored_artifacts.get(persisted.artifact) == b"workflow-side-effect"
