from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class RetentionRule(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    artifact_role: str = Field(min_length=1)
    retention_seconds: int = Field(gt=0, le=31_536_000)


class RetentionResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    planned: int = Field(ge=0)
    deleted: int = Field(ge=0)
    failed: int = Field(ge=0)
    retained: int = Field(ge=0)
    shared: int = Field(ge=0)
