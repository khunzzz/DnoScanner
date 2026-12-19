from __future__ import annotations

from typing import Protocol

from dnoscanner.contracts.extensions import ExtensionHealth
from dnoscanner.contracts.protocols import ProtocolDescriptor, ProtocolRequest, ProtocolResult
from dnoscanner.ports.execution import ResolvedEndpoint


class ProtocolAdapter(Protocol):
    def descriptor(self) -> ProtocolDescriptor: ...

    async def health(self) -> ExtensionHealth: ...

    async def execute(self, request: ProtocolRequest, endpoint: ResolvedEndpoint) -> ProtocolResult: ...
