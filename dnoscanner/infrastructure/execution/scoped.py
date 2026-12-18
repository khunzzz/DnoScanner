from __future__ import annotations

import asyncio
import ipaddress
import socket
from datetime import datetime

from dnoscanner.domain.engagement import Origin, Scope
from dnoscanner.domain.execution import Action
from dnoscanner.ports.clock import Clock, SystemClock
from dnoscanner.ports.execution import ActionExecutor, ExecutionContext, ExecutorResult, ResolvedEndpoint


class ExecutionScopeError(RuntimeError):
    pass


class ScopeResolver:
    async def resolve(self, scope: Scope, origin: Origin, now: datetime) -> ResolvedEndpoint:
        scope.assert_active(now)
        try:
            records = await asyncio.to_thread(
                socket.getaddrinfo,
                origin.host,
                origin.port,
                0,
                socket.SOCK_STREAM,
            )
        except socket.gaierror as exc:
            raise ExecutionScopeError(f"DNS resolution failed for {origin.host}: {exc}") from exc
        for family, _, _, _, sockaddr in records:
            address = ipaddress.ip_address(sockaddr[0])
            if scope.allows_address(address):
                return ResolvedEndpoint(ip=str(address), port=sockaddr[1], family=family)
        raise ExecutionScopeError(f"No resolved address for {origin.host} is inside allowed networks")


class ScopedActionExecutor:
    def __init__(
        self,
        delegate: ActionExecutor,
        scope: Scope,
        *,
        resolver: ScopeResolver | None = None,
        clock: Clock | None = None,
    ) -> None:
        self._delegate = delegate
        self._scope = scope
        self._resolver = resolver or ScopeResolver()
        self._clock = clock or SystemClock()

    async def execute(
        self,
        action: Action,
        attempt: int,
        context: ExecutionContext | None = None,
    ) -> ExecutorResult:
        if not action.spec.kind.startswith("http."):
            return await self._delegate.execute(action, attempt, context)
        origin = Origin.parse(action.spec.target)
        scope = self._scope if context is None else context.scope
        resolved = await self._resolver.resolve(scope, origin, self._clock.now())
        result = await self._delegate.execute(action, attempt, context)
        return result.model_copy(update={"resolved_addresses": (resolved,)})
