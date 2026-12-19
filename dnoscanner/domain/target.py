from __future__ import annotations

from dataclasses import replace
from datetime import datetime

from pydantic.dataclasses import dataclass

from .common import Fingerprint, deterministic_id, require_utc, utc_now
from .errors import InvariantViolation
from .ids import EngagementId, TargetProfileId


@dataclass(frozen=True, slots=True)
class TargetProfile:
    id: TargetProfileId
    engagement_id: EngagementId
    origins: tuple[str, ...]
    protocols: tuple[str, ...]
    roles: tuple[str, ...]
    risk_areas: tuple[str, ...]
    capabilities: tuple[str, ...]
    endpoint_count: int
    observation_count: int
    state_hash: Fingerprint
    version: int
    created_at: datetime
    updated_at: datetime

    def __post_init__(self) -> None:
        if self.version < 1 or self.endpoint_count < 0 or self.observation_count < 0:
            raise InvariantViolation("Target profile version and counters are invalid")
        for values in (self.origins, self.protocols, self.roles, self.risk_areas, self.capabilities):
            if len(set(values)) != len(values) or list(values) != sorted(values):
                raise InvariantViolation("Target profile values must be sorted and unique")
        require_utc(self.created_at, "target profile creation")
        require_utc(self.updated_at, "target profile update")
        if self.updated_at < self.created_at:
            raise InvariantViolation("Target profile update cannot precede creation")

    @classmethod
    def create(
        cls,
        engagement_id: EngagementId,
        *,
        origins: tuple[str, ...],
        protocols: tuple[str, ...],
        roles: tuple[str, ...],
        risk_areas: tuple[str, ...],
        capabilities: tuple[str, ...],
        endpoint_count: int,
        observation_count: int,
        state_hash: Fingerprint,
        created_at: datetime | None = None,
    ) -> TargetProfile:
        now = created_at or utc_now()
        return cls(
            TargetProfileId(deterministic_id("dnoscanner.target-profile.v1", str(engagement_id))),
            engagement_id,
            tuple(sorted(set(origins))),
            tuple(sorted(set(protocols))),
            tuple(sorted(set(roles))),
            tuple(sorted(set(risk_areas))),
            tuple(sorted(set(capabilities))),
            endpoint_count,
            observation_count,
            state_hash,
            1,
            now,
            now,
        )

    def refresh(
        self,
        *,
        origins: tuple[str, ...],
        protocols: tuple[str, ...],
        roles: tuple[str, ...],
        risk_areas: tuple[str, ...],
        capabilities: tuple[str, ...],
        endpoint_count: int,
        observation_count: int,
        state_hash: Fingerprint,
        now: datetime,
    ) -> TargetProfile:
        if state_hash == self.state_hash:
            return self
        return replace(
            self,
            origins=tuple(sorted(set(origins))),
            protocols=tuple(sorted(set(protocols))),
            roles=tuple(sorted(set(roles))),
            risk_areas=tuple(sorted(set(risk_areas))),
            capabilities=tuple(sorted(set(capabilities))),
            endpoint_count=endpoint_count,
            observation_count=observation_count,
            state_hash=state_hash,
            version=self.version + 1,
            updated_at=now,
        )
