from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from dnoscanner.domain.ids import WorkerId, WorkspaceId


class WorkerEnrollmentRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1)
    workspace_ids: tuple[WorkspaceId, ...] = Field(min_length=1)
    capabilities: tuple[str, ...] = Field(min_length=1)


class WorkerHeartbeatRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    worker_id: WorkerId
    expected_version: int = Field(ge=1)
