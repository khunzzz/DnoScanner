from __future__ import annotations

from collections.abc import Callable
from uuid import UUID

from dnoscanner.application.errors import AggregateAlreadyExists
from dnoscanner.application.extensions import ExtensionRegistry
from dnoscanner.application.unit_of_work import UnitOfWork
from dnoscanner.contracts.events import EventEnvelope
from dnoscanner.contracts.extensions import ExtensionManifest
from dnoscanner.domain.ids import WorkspaceId
from dnoscanner.domain.publication import ExtensionPublication, PublicationState
from dnoscanner.ports.clock import Clock
from dnoscanner.ports.extensions import ExtensionChecks


class ExtensionPublicationError(RuntimeError):
    pass


class ExtensionPublicationService:
    def __init__(
        self,
        uow_factory: Callable[[], UnitOfWork],
        registry: ExtensionRegistry,
        checks: ExtensionChecks,
        clock: Clock,
    ) -> None:
        self._uow_factory = uow_factory
        self._registry = registry
        self._checks = checks
        self._clock = clock

    async def publish(
        self,
        workspace_id: WorkspaceId,
        manifest: ExtensionManifest,
        *,
        core_version: str,
        actor: str,
        correlation_id: UUID,
    ) -> ExtensionPublication:
        if not manifest.compatible_with(core_version):
            raise ValueError("Extension is incompatible with this core")
        publication = ExtensionPublication.create(manifest.name, manifest.version, self._clock.now())
        async with self._uow_factory() as uow:
            existing = await uow.publications.get(workspace_id, publication.id)
            if existing is not None:
                if existing.state == PublicationState.ENABLED:
                    try:
                        self._registry.get(manifest.name, manifest.version, core_version)
                    except KeyError:
                        self._registry.register(manifest)
                    await uow.commit()
                    return existing
                raise AggregateAlreadyExists("publication", publication.id)
            await uow.publications.add(workspace_id, publication)
            await self._event(uow, workspace_id, publication, actor, correlation_id)
            await uow.commit()
        try:
            await self._checks.offline(manifest)
            publication = await self._advance(
                workspace_id, publication, PublicationState.VALIDATED, actor, correlation_id
            )
            await self._checks.sandbox(manifest)
            publication = await self._advance(workspace_id, publication, PublicationState.CANARY, actor, correlation_id)
            await self._checks.canary(manifest)
            publication = await self._advance(
                workspace_id, publication, PublicationState.ENABLED, actor, correlation_id
            )
        except Exception as exc:
            await self._rollback(workspace_id, publication, actor, correlation_id)
            raise ExtensionPublicationError("Extension validation or canary failed") from exc
        self._registry.register(manifest)
        return publication

    async def _advance(
        self,
        workspace_id: WorkspaceId,
        publication: ExtensionPublication,
        state: PublicationState,
        actor: str,
        correlation_id: UUID,
    ) -> ExtensionPublication:
        now = self._clock.now()
        match state:
            case PublicationState.VALIDATED:
                updated = publication.validated(now)
            case PublicationState.CANARY:
                updated = publication.canary(now)
            case PublicationState.ENABLED:
                updated = publication.enable(now)
            case _:
                raise ValueError("Unsupported publication transition")
        async with self._uow_factory() as uow:
            await uow.publications.save(workspace_id, updated, publication.version)
            await self._event(uow, workspace_id, updated, actor, correlation_id)
            await uow.commit()
        return updated

    async def _rollback(
        self,
        workspace_id: WorkspaceId,
        publication: ExtensionPublication,
        actor: str,
        correlation_id: UUID,
    ) -> None:
        if publication.state == PublicationState.ROLLED_BACK:
            return
        updated = publication.rollback(self._clock.now())
        async with self._uow_factory() as uow:
            await uow.publications.save(workspace_id, updated, publication.version)
            await self._event(uow, workspace_id, updated, actor, correlation_id)
            await uow.commit()

    @staticmethod
    async def _event(
        uow: UnitOfWork,
        workspace_id: WorkspaceId,
        publication: ExtensionPublication,
        actor: str,
        correlation_id: UUID,
    ) -> None:
        await uow.events.append(
            workspace_id,
            EventEnvelope.create(
                event_type="extension.publication_updated",
                schema_version=1,
                occurred_at=publication.updated_at,
                workspace_id=workspace_id,
                aggregate_type="extension_publication",
                aggregate_id=publication.id,
                aggregate_version=publication.version,
                actor=actor,
                correlation_id=correlation_id,
                payload={
                    "name": publication.name,
                    "version": publication.extension_version,
                    "state": publication.state.value,
                },
            ),
        )
