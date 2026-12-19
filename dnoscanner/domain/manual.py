from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from enum import StrEnum

from pydantic.dataclasses import dataclass

from .common import require_utc, utc_now
from .errors import InvalidTransition, InvariantViolation
from .ids import EngagementId, InterceptId, RequestTemplateId, new_id


class InterceptState(StrEnum):
    HELD = "held"
    FORWARDED = "forwarded"
    DROPPED = "dropped"


@dataclass(frozen=True, slots=True)
class InterceptedRequest:
    id: InterceptId
    engagement_id: EngagementId
    original_template_id: RequestTemplateId
    current_template_id: RequestTemplateId
    state: InterceptState
    created_at: datetime
    updated_at: datetime
    version: int = 1

    def __post_init__(self) -> None:
        require_utc(self.created_at, "intercept creation")
        require_utc(self.updated_at, "intercept update")
        if self.updated_at < self.created_at or self.version < 1:
            raise InvariantViolation("Intercept time/version is invalid")

    @classmethod
    def hold(
        cls,
        engagement_id: EngagementId,
        template_id: RequestTemplateId,
        now: datetime | None = None,
    ) -> InterceptedRequest:
        created = now or utc_now()
        return cls(
            InterceptId(new_id()), engagement_id, template_id, template_id, InterceptState.HELD, created, created
        )

    def modified(self, template_id: RequestTemplateId, now: datetime) -> InterceptedRequest:
        self._require_held()
        return self._change(now, current_template_id=template_id)

    def forwarded(self, now: datetime) -> InterceptedRequest:
        if self.state == InterceptState.FORWARDED:
            return self
        self._require_held()
        return self._change(now, state=InterceptState.FORWARDED)

    def drop(self, now: datetime) -> InterceptedRequest:
        self._require_held()
        return self._change(now, state=InterceptState.DROPPED)

    def _require_held(self) -> None:
        if self.state != InterceptState.HELD:
            raise InvalidTransition(f"Intercepted request must be held, current state is {self.state}")

    def _change(self, now: datetime, **changes: object) -> InterceptedRequest:
        if now < self.updated_at:
            raise InvariantViolation("Intercept time cannot move backwards")
        return replace(self, updated_at=now, version=self.version + 1, **changes)  # type: ignore[arg-type]
