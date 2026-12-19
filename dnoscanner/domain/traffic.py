from __future__ import annotations

from datetime import datetime

from pydantic.dataclasses import dataclass

from .common import deterministic_id, require_text, require_utc, utc_now
from .errors import InvariantViolation
from .ids import EngagementId, TrafficAnnotationId, TrafficExchangeId


@dataclass(frozen=True, slots=True)
class TrafficAnnotation:
    id: TrafficAnnotationId
    engagement_id: EngagementId
    exchange_id: TrafficExchangeId
    actor: str
    text: str
    created_at: datetime

    def __post_init__(self) -> None:
        require_text(self.actor, "annotation actor")
        require_text(self.text, "annotation text")
        require_utc(self.created_at, "annotation creation")
        if len(self.text) > 10_000:
            raise InvariantViolation("Traffic annotation exceeds 10000 characters")

    @classmethod
    def create(
        cls,
        engagement_id: EngagementId,
        exchange_id: TrafficExchangeId,
        actor: str,
        text: str,
        now: datetime | None = None,
    ) -> TrafficAnnotation:
        identifier = TrafficAnnotationId(
            deterministic_id("dnoscanner.traffic.annotation.v1", (str(exchange_id), actor, text))
        )
        return cls(identifier, engagement_id, exchange_id, actor, text, now or utc_now())
