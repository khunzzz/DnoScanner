from __future__ import annotations

from typing import Protocol

from dnoscanner.contracts.backup import SchemaMigrationVersion
from dnoscanner.domain.ids import WorkspaceId


class BackupStore(Protocol):
    async def export(self, workspace_id: WorkspaceId) -> dict[str, tuple[dict[str, object], ...]]: ...

    async def restore(self, workspace_id: WorkspaceId, tables: dict[str, tuple[dict[str, object], ...]]) -> None: ...

    async def schema_versions(self) -> tuple[SchemaMigrationVersion, ...]: ...


class VaultBackupMetadataProvider(Protocol):
    def backup_key_fingerprint(self) -> str: ...
