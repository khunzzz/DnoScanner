from __future__ import annotations

from typing import Protocol

from dnoscanner.contracts.events import EventEnvelope


class EventPublisher(Protocol):
    async def publish(self, event: EventEnvelope) -> None: ...
