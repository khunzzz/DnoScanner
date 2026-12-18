from __future__ import annotations

from pydantic.dataclasses import dataclass

from .errors import InvariantViolation
from .ids import EngagementId


@dataclass(frozen=True, slots=True)
class SecretRef:
    id: str
    engagement_id: EngagementId
    version: int = 1

    def __post_init__(self) -> None:
        if not self.id.strip():
            raise InvariantViolation("Secret reference ID must not be empty")
        if self.version < 1:
            raise InvariantViolation("Secret reference version must be positive")

    @property
    def key(self) -> str:
        return f"{self.id}:{self.version}"
