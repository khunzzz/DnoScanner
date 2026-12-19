from __future__ import annotations

import json
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator

from dnoscanner.domain.common import canonical_json


class EventEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    event_id: UUID = Field(default_factory=uuid4)
    event_type: str = Field(pattern=r"^[a-z][a-z0-9_.]+$")
    schema_version: int = Field(ge=1)
    occurred_at: datetime
    workspace_id: UUID
    engagement_id: UUID | None = None
    aggregate_type: str = Field(pattern=r"^[a-z][a-z0-9_]+$")
    aggregate_id: UUID
    aggregate_version: int = Field(ge=1)
    actor: str = Field(min_length=1)
    correlation_id: UUID
    causation_id: UUID | None = None
    payload_json: str

    @field_validator("occurred_at")
    @classmethod
    def validate_timestamp(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("Event timestamp must be timezone-aware")
        return value

    @field_validator("payload_json")
    @classmethod
    def validate_payload(cls, value: str) -> str:
        try:
            payload = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError("Event payload must be valid JSON") from exc
        if not isinstance(payload, dict) or canonical_json(payload) != value:
            raise ValueError("Event payload must be a canonical JSON object")
        return value

    @classmethod
    def create(
        cls,
        *,
        event_type: str,
        schema_version: int,
        occurred_at: datetime,
        workspace_id: UUID,
        aggregate_type: str,
        aggregate_id: UUID,
        aggregate_version: int,
        actor: str,
        correlation_id: UUID,
        engagement_id: UUID | None = None,
        causation_id: UUID | None = None,
        payload: dict[str, Any] | None = None,
        event_id: UUID | None = None,
    ) -> EventEnvelope:
        return cls(
            event_id=event_id or uuid4(),
            event_type=event_type,
            schema_version=schema_version,
            occurred_at=occurred_at,
            workspace_id=workspace_id,
            engagement_id=engagement_id,
            aggregate_type=aggregate_type,
            aggregate_id=aggregate_id,
            aggregate_version=aggregate_version,
            actor=actor,
            correlation_id=correlation_id,
            causation_id=causation_id,
            payload_json=canonical_json(payload or {}),
        )

    @classmethod
    def from_json_value(cls, value: object) -> EventEnvelope:
        return cls.model_validate_json(canonical_json(value))

    @property
    def payload(self) -> dict[str, Any]:
        value = json.loads(self.payload_json)
        if not isinstance(value, dict):
            raise ValueError("Event payload must be an object")
        return value

    def to_canonical_bytes(self) -> bytes:
        return canonical_json(self.model_dump(mode="json")).encode("utf-8")


class DeadLetter(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    event: EventEnvelope
    attempts: int = Field(ge=0)
    dead_lettered_at: datetime
    last_error: str
