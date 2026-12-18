from __future__ import annotations

import re
from datetime import datetime

from pydantic.dataclasses import dataclass

from .common import require_text, require_utc, utc_now
from .errors import InvariantViolation
from .ids import DomainPackId, EngagementId, EvidenceId, InvariantId, new_id


@dataclass(frozen=True, slots=True)
class WorkflowTransition:
    workflow: str
    name: str
    from_state: str
    to_state: str
    actor: str
    action: str
    invariant_ids: tuple[InvariantId, ...] = ()

    def __post_init__(self) -> None:
        for value in (self.workflow, self.name, self.from_state, self.to_state, self.actor, self.action):
            require_text(value, "workflow transition field")


@dataclass(frozen=True, slots=True)
class BusinessInvariant:
    id: InvariantId
    workflow: str
    statement: str
    actor: str
    resource: str
    status: str = "assumed"
    evidence_ids: tuple[EvidenceId, ...] = ()

    def __post_init__(self) -> None:
        for value in (self.workflow, self.statement, self.actor, self.resource):
            require_text(value, "business invariant field")
        if self.status not in {"assumed", "observed", "confirmed", "refuted", "third_party_claim"}:
            raise InvariantViolation("Unknown invariant status")
        if self.status not in {"assumed"} and not self.evidence_ids:
            raise InvariantViolation("Invariant assessment requires evidence")

    @classmethod
    def create(cls, workflow: str, statement: str, actor: str, resource: str) -> BusinessInvariant:
        return cls(InvariantId(new_id()), workflow, statement, actor, resource)

    def assess(self, status: str, evidence_ids: tuple[EvidenceId, ...]) -> BusinessInvariant:
        if self.status == status:
            return self
        if status not in {"observed", "confirmed", "refuted"}:
            raise InvariantViolation("Assessment status must be observed, confirmed, or refuted")
        if not evidence_ids:
            raise InvariantViolation("Invariant assessment requires evidence")
        return BusinessInvariant(
            self.id, self.workflow, self.statement, self.actor, self.resource, status, evidence_ids
        )


@dataclass(frozen=True, slots=True)
class DomainPack:
    id: DomainPackId
    engagement_id: EngagementId
    name: str
    pack_version: str
    transitions: tuple[WorkflowTransition, ...]
    invariants: tuple[BusinessInvariant, ...]
    references: tuple[str, ...]
    created_at: datetime
    api_version: int = 1
    version: int = 1

    def __post_init__(self) -> None:
        if not re.fullmatch(r"[a-z][a-z0-9._-]+", self.name):
            raise InvariantViolation("Invalid domain pack name")
        if not re.fullmatch(r"\d+\.\d+\.\d+", self.pack_version):
            raise InvariantViolation("Domain pack version must be semantic")
        if self.api_version != 1 or self.version < 1:
            raise InvariantViolation("Unsupported domain pack version")
        require_utc(self.created_at, "domain pack creation time")
        if len({item.id for item in self.invariants}) != len(self.invariants):
            raise InvariantViolation("Domain pack invariant IDs must be unique")
        transition_invariants = {item.id for item in self.invariants}
        for transition in self.transitions:
            if not set(transition.invariant_ids).issubset(transition_invariants):
                raise InvariantViolation("Transition references an unknown invariant")

    @classmethod
    def create(
        cls,
        engagement_id: EngagementId,
        name: str,
        pack_version: str,
        transitions: tuple[WorkflowTransition, ...],
        invariants: tuple[BusinessInvariant, ...],
        references: tuple[str, ...] = (),
        *,
        created_at: datetime | None = None,
    ) -> DomainPack:
        return cls(
            DomainPackId(new_id()),
            engagement_id,
            name,
            pack_version,
            transitions,
            invariants,
            references,
            created_at or utc_now(),
        )
