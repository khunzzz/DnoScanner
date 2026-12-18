from __future__ import annotations

from pydantic.dataclasses import dataclass

from .engagement import Origin
from .errors import InvariantViolation


@dataclass(frozen=True, slots=True)
class NoiseLimit:
    requests_per_second: float = 2.0
    max_concurrency: int = 2
    max_requests: int = 120
    timeout_seconds: float = 10.0
    max_retries: int = 1
    backoff_seconds: float = 1.0
    max_response_bytes: int = 262_144

    def __post_init__(self) -> None:
        if not 0.01 <= self.requests_per_second <= 120:
            raise InvariantViolation("Request rate must be between 0.01 and 120")
        if not 1 <= self.max_concurrency <= 100:
            raise InvariantViolation("Request concurrency must be between 1 and 100")
        if not 1 <= self.max_requests <= 100_000:
            raise InvariantViolation("Request limit must be between 1 and 100000")
        if not 0.1 <= self.timeout_seconds <= 120:
            raise InvariantViolation("Request timeout must be between 0.1 and 120")
        if not 0 <= self.max_retries <= 10:
            raise InvariantViolation("Request retries must be between 0 and 10")
        if not 0 <= self.backoff_seconds <= 300:
            raise InvariantViolation("Backoff must be between 0 and 300")
        if not 1024 <= self.max_response_bytes <= 5_000_000:
            raise InvariantViolation("Response limit must be between 1024 and 5000000")


@dataclass(frozen=True, slots=True)
class NoiseOverride:
    origin: Origin
    limit: NoiseLimit


@dataclass(frozen=True, slots=True)
class NoiseProfile:
    name: str
    limit: NoiseLimit = NoiseLimit()
    overrides: tuple[NoiseOverride, ...] = ()

    def __post_init__(self) -> None:
        if self.name not in {"passive", "low", "normal", "aggressive", "custom"}:
            raise InvariantViolation("Unknown noise profile")
        origins = [override.origin for override in self.overrides]
        if len(set(origins)) != len(origins):
            raise InvariantViolation("Noise overrides must have unique origins")

    @classmethod
    def preset(cls, name: str) -> NoiseProfile:
        limits = {
            "passive": NoiseLimit(requests_per_second=0.2, max_concurrency=1, max_requests=30),
            "low": NoiseLimit(requests_per_second=0.5, max_concurrency=1, max_requests=60),
            "normal": NoiseLimit(),
            "aggressive": NoiseLimit(requests_per_second=10, max_concurrency=8, max_requests=1000),
            "custom": NoiseLimit(),
        }
        try:
            return cls(name, limits[name])
        except KeyError as exc:
            raise InvariantViolation("Unknown noise profile") from exc

    def for_origin(self, origin: Origin) -> NoiseLimit:
        for override in self.overrides:
            if override.origin == origin:
                return override.limit
        return self.limit
