from __future__ import annotations

from collections.abc import Callable
from uuid import UUID

from dnoscanner.application.errors import AggregateAlreadyExists, AggregateNotFound
from dnoscanner.application.unit_of_work import UnitOfWork
from dnoscanner.contracts.events import EventEnvelope
from dnoscanner.contracts.traffic import TrafficExchange
from dnoscanner.domain.ids import EngagementId, TrafficExchangeId, WorkspaceId
from dnoscanner.ports.repositories import EventRecord


class TrafficService:
    def __init__(self, uow_factory: Callable[[], UnitOfWork]) -> None:
        self._uow_factory = uow_factory

    async def record(
        self,
        workspace_id: WorkspaceId,
        exchange: TrafficExchange,
        *,
        actor: str,
        correlation_id: UUID,
    ) -> TrafficExchange:
        async with self._uow_factory() as uow:
            result = await self.record_in_transaction(
                uow, workspace_id, exchange, actor=actor, correlation_id=correlation_id
            )
            await uow.commit()
        return result

    async def record_in_transaction(
        self,
        uow: UnitOfWork,
        workspace_id: WorkspaceId,
        exchange: TrafficExchange,
        *,
        actor: str,
        correlation_id: UUID,
    ) -> TrafficExchange:
        existing = await uow.traffic.get(workspace_id, exchange.id)
        if existing is not None:
            if existing != exchange:
                raise AggregateAlreadyExists("traffic_exchange", exchange.id)
            return existing
        await uow.traffic.add(workspace_id, exchange)
        await uow.events.append(
            workspace_id,
            EventEnvelope.create(
                event_type="traffic.recorded",
                schema_version=1,
                occurred_at=exchange.recorded_at,
                workspace_id=workspace_id,
                engagement_id=exchange.engagement_id,
                aggregate_type="traffic_exchange",
                aggregate_id=exchange.id,
                aggregate_version=1,
                actor=actor,
                correlation_id=correlation_id,
                payload={
                    "exchange_id": str(exchange.id),
                    "action_id": str(exchange.action_id) if exchange.action_id is not None else None,
                    "origin": exchange.origin.key,
                    "method": exchange.method,
                    "path": exchange.path,
                    "status_code": exchange.status_code,
                    "role": exchange.role,
                    "duration_ms": exchange.duration_ms,
                    "scope_version": exchange.scope_version,
                    "session_version": exchange.session_version,
                    "evidence_ids": [str(item) for item in exchange.evidence_ids],
                    "proxy_chain": list(exchange.proxy_chain),
                },
            ),
        )
        return exchange

    async def list(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        *,
        role: str | None = None,
    ) -> tuple[TrafficExchange, ...]:
        async with self._uow_factory() as uow:
            exchanges = await uow.traffic.list(workspace_id, engagement_id)
            await uow.commit()
        return tuple(exchange for exchange in exchanges if role is None or exchange.role == role)

    async def get(
        self,
        workspace_id: WorkspaceId,
        exchange_id: TrafficExchangeId,
    ) -> TrafficExchange:
        async with self._uow_factory() as uow:
            exchange = await uow.traffic.get(workspace_id, exchange_id)
            await uow.commit()
        if exchange is None:
            raise AggregateNotFound("traffic_exchange", exchange_id)
        return exchange

    async def follow(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        *,
        after: int = 0,
        limit: int = 100,
        role: str | None = None,
    ) -> tuple[EventRecord, ...]:
        async with self._uow_factory() as uow:
            records = await uow.events.read(
                workspace_id,
                engagement_id,
                after=after,
                limit=limit,
                event_types=("traffic.recorded",),
                role=role,
            )
            await uow.commit()
        return records
