from __future__ import annotations

from typing import Protocol

from pydantic import BaseModel, ConfigDict

from dnoscanner.contracts.sandbox import SandboxCapabilities, SandboxResult, TaskSpec
from dnoscanner.ports.execution import ExecutionContext


class SandboxHealth(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    available: bool
    detail: str = ""


class SandboxProvider(Protocol):
    def capabilities(self) -> SandboxCapabilities: ...

    async def health(self) -> SandboxHealth: ...

    async def run(self, task: TaskSpec, context: ExecutionContext | None = None) -> SandboxResult: ...
