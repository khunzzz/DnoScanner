from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any
from uuid import UUID, uuid5

from pydantic.dataclasses import dataclass

from .errors import InvariantViolation


def utc_now() -> datetime:
    return datetime.now(UTC)


def require_utc(value: datetime, field_name: str) -> None:
    if value.tzinfo is None or value.utcoffset() is None:
        raise InvariantViolation(f"{field_name} must be timezone-aware")


def require_text(value: str, field_name: str) -> None:
    if not value.strip():
        raise InvariantViolation(f"{field_name} must not be empty")


def normalize_text(value: str) -> str:
    return " ".join(value.casefold().split())


def _json_default(value: object) -> str:
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    raise TypeError(f"Unsupported canonical JSON value: {type(value).__name__}")


def canonical_json(value: object) -> str:
    return json.dumps(
        value,
        default=_json_default,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
        sort_keys=True,
    )


@dataclass(frozen=True, slots=True)
class Fingerprint:
    value: str

    def __post_init__(self) -> None:
        if len(self.value) != 64 or any(char not in "0123456789abcdef" for char in self.value):
            raise InvariantViolation("Fingerprint must be a lowercase SHA-256 hex digest")

    @classmethod
    def create(cls, namespace: str, value: object) -> Fingerprint:
        require_text(namespace, "namespace")
        payload = canonical_json({"namespace": namespace, "value": value}).encode("utf-8")
        return cls(hashlib.sha256(payload).hexdigest())

    @classmethod
    def for_bytes(cls, payload: bytes) -> Fingerprint:
        return cls(hashlib.sha256(payload).hexdigest())

    def __str__(self) -> str:
        return self.value


def deterministic_id(namespace: str, value: object) -> UUID:
    require_text(namespace, "deterministic ID namespace")
    return uuid5(UUID("6ba7b811-9dad-11d1-80b4-00c04fd430c8"), canonical_json({"namespace": namespace, "value": value}))


def immutable_attributes(values: dict[str, Any]) -> tuple[tuple[str, str], ...]:
    return tuple((key, canonical_json(values[key])) for key in sorted(values))
