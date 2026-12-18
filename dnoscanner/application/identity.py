from __future__ import annotations

import secrets
from collections.abc import Callable
from uuid import UUID

from dnoscanner.application.errors import AggregateNotFound
from dnoscanner.application.unit_of_work import UnitOfWork
from dnoscanner.contracts.events import EventEnvelope
from dnoscanner.domain.identity import IdentityStatus, TestIdentity
from dnoscanner.domain.ids import EngagementId, IdentityId, WorkspaceId
from dnoscanner.ports.clock import Clock
from dnoscanner.ports.mailbox import MailboxProvider
from dnoscanner.ports.secrets import SecretVault


class IdentityFactory:
    def __init__(
        self,
        uow_factory: Callable[[], UnitOfWork],
        vault: SecretVault,
        mailbox: MailboxProvider,
        clock: Clock,
    ) -> None:
        self._uow_factory = uow_factory
        self._vault = vault
        self._mailbox = mailbox
        self._clock = clock

    async def allocate(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        role: str,
        *,
        email_domain: str,
        actor: str,
        correlation_id: UUID,
    ) -> TestIdentity:
        local = f"{role}-{secrets.token_hex(6)}".lower()
        email = f"{local}@{email_domain}"
        password_ref = await self._vault.create(engagement_id, secrets.token_urlsafe(24).encode())
        mailbox_id = await self._mailbox.allocate_mailbox(email)
        identity = TestIdentity.create(
            engagement_id,
            role,
            email,
            mailbox_id,
            password_ref,
            created_at=self._clock.now(),
        )
        async with self._uow_factory() as uow:
            await uow.identities.add(workspace_id, identity)
            await self._event(uow, workspace_id, identity, "identity.created", actor, correlation_id)
            await uow.commit()
        return identity

    async def mark_cleaned(
        self,
        workspace_id: WorkspaceId,
        identity_id: IdentityId,
        *,
        actor: str,
        correlation_id: UUID,
    ) -> TestIdentity:
        async with self._uow_factory() as uow:
            identity = await uow.identities.get(workspace_id, identity_id)
            if identity is None:
                raise AggregateNotFound("identity", identity_id)
            identity = identity.mark_cleaned(self._clock.now())
            await uow.identities.save(workspace_id, identity, identity.version - 1)
            await self._event(uow, workspace_id, identity, "identity.cleaned", actor, correlation_id)
            await uow.commit()
        return identity

    async def mark_status(
        self,
        workspace_id: WorkspaceId,
        identity: TestIdentity,
        status: IdentityStatus,
        *,
        actor: str,
        correlation_id: UUID,
    ) -> TestIdentity:
        now = self._clock.now()
        updated = identity.mark_registered(now) if status == IdentityStatus.REGISTERED else identity.mark_blocked(now)
        async with self._uow_factory() as uow:
            await uow.identities.save(workspace_id, updated, identity.version)
            await self._event(uow, workspace_id, updated, "identity.status_changed", actor, correlation_id)
            await uow.commit()
        return updated

    @staticmethod
    async def _event(
        uow: UnitOfWork,
        workspace_id: WorkspaceId,
        identity: TestIdentity,
        event_type: str,
        actor: str,
        correlation_id: UUID,
    ) -> None:
        await uow.events.append(
            workspace_id,
            EventEnvelope.create(
                event_type=event_type,
                schema_version=1,
                occurred_at=identity.updated_at,
                workspace_id=workspace_id,
                engagement_id=identity.engagement_id,
                aggregate_type="identity",
                aggregate_id=identity.id,
                aggregate_version=identity.version,
                actor=actor,
                correlation_id=correlation_id,
                payload={
                    "identity_id": str(identity.id),
                    "status": identity.status.value,
                    "cleanup_required": identity.cleanup_required,
                },
            ),
        )
