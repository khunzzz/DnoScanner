from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Protocol
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from dnoscanner.contracts.context import LLMCallTelemetry
from dnoscanner.contracts.submissions import ActionSubmission
from dnoscanner.domain.ids import EvidenceId


class FreehandResponse(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    summary: str
    completion_requested: bool = False


class ShellResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    exit_code: int | None
    stdout: str
    stderr: str
    status: str


class FreehandMeter(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    actions: int = Field(ge=0)
    elapsed_seconds: float = Field(ge=0)
    remaining_seconds: float = Field(ge=0)


class FreehandResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: UUID
    mode: str = "freehand"
    model_id: str
    response: FreehandResponse
    actions: int = Field(ge=0)
    evidence_ids: tuple[EvidenceId, ...] = ()
    telemetry: LLMCallTelemetry


class FreehandModelResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    response: FreehandResponse
    telemetry: LLMCallTelemetry


ShellCallback = Callable[[tuple[str, ...], float], Awaitable[ShellResult]]


class FreehandModel(Protocol):
    async def run(self, prompt: str, shell: ShellCallback) -> FreehandModelResult: ...


class FreehandTaskRunner(Protocol):
    async def run(self, submission: ActionSubmission) -> ShellResult: ...
