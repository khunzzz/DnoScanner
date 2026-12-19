from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from enum import StrEnum

from pydantic.dataclasses import dataclass

from .common import deterministic_id, require_text, require_utc, utc_now
from .errors import InvalidTransition, InvariantViolation
from .ids import PublicationId


class PublicationState(StrEnum):
    PROPOSED = "proposed"
    VALIDATED = "validated"
    CANARY = "canary"
    ENABLED = "enabled"
    ROLLED_BACK = "rolled_back"


@dataclass(frozen=True, slots=True)
class ExtensionPublication:
    id: PublicationId
    name: str
    extension_version: str
    state: PublicationState
    created_at: datetime
    updated_at: datetime
    version: int = 1

    def __post_init__(self) -> None:
        require_text(self.name, "publication name")
        require_text(self.extension_version, "publication version")
        require_utc(self.created_at, "publication creation")
        require_utc(self.updated_at, "publication update")
        if self.updated_at < self.created_at or self.version < 1:
            raise InvariantViolation("Publication time/version is invalid")

    @classmethod
    def create(cls, name: str, version: str, now: datetime | None = None) -> ExtensionPublication:
        created = now or utc_now()
        identifier = PublicationId(deterministic_id("dnoscanner.publication.v1", (name, version)))
        return cls(identifier, name, version, PublicationState.PROPOSED, created, created)

    def validated(self, now: datetime) -> ExtensionPublication:
        return self._transition(PublicationState.VALIDATED, now, PublicationState.PROPOSED)

    def canary(self, now: datetime) -> ExtensionPublication:
        return self._transition(PublicationState.CANARY, now, PublicationState.VALIDATED)

    def enable(self, now: datetime) -> ExtensionPublication:
        return self._transition(PublicationState.ENABLED, now, PublicationState.CANARY)

    def rollback(self, now: datetime) -> ExtensionPublication:
        if self.state == PublicationState.ROLLED_BACK:
            raise InvalidTransition("Publication is already rolled back")
        return self._change(PublicationState.ROLLED_BACK, now)

    def _transition(
        self,
        state: PublicationState,
        now: datetime,
        expected: PublicationState,
    ) -> ExtensionPublication:
        if self.state != expected:
            raise InvalidTransition(f"Publication must be {expected.value}")
        return self._change(state, now)

    def _change(self, state: PublicationState, now: datetime) -> ExtensionPublication:
        if now < self.updated_at:
            raise InvariantViolation("Publication time cannot move backwards")
        return replace(self, state=state, updated_at=now, version=self.version + 1)
