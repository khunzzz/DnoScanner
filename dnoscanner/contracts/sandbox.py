from __future__ import annotations

import re
from datetime import datetime
from enum import StrEnum
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from dnoscanner.domain.common import Fingerprint
from dnoscanner.domain.evidence import ArtifactRef
from dnoscanner.domain.ids import EngagementId, TaskId
from dnoscanner.domain.secrets import SecretRef

PINNED_IMAGE = re.compile(r"^(?:[a-z0-9./_-]+(?::[a-zA-Z0-9._-]+)?@)?sha256:[0-9a-f]{64}$")


class SandboxBackend(StrEnum):
    DOCKER = "docker"
    GVISOR = "gvisor"
    FIRECRACKER = "firecracker"


class SandboxResources(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    cpu_milli: int = Field(1000, ge=100, le=16_000)
    memory_mb: int = Field(512, ge=64, le=16_384)
    pids: int = Field(128, ge=16, le=4096)
    storage_mb: int = Field(256, ge=16, le=16_384)
    max_output_bytes: int = Field(1_000_000, ge=1024, le=20_000_000)
    max_artifacts: int = Field(20, ge=1, le=100)


class NetworkProfile(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    mode: str = "none"
    max_requests: int = Field(100, ge=1, le=10_000)
    requests_per_second: float = Field(2.0, gt=0, le=120)

    @model_validator(mode="after")
    def validate_mode(self) -> NetworkProfile:
        if self.mode not in {"none", "scoped"}:
            raise ValueError("Network mode must be none or scoped")
        return self


class NetworkRequestRecord(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    action_id: str
    method: str
    origin: str
    path: str
    resolved_ip: str | None
    allowed: bool
    status_code: int | None = None
    duration_ms: int = Field(ge=0)
    reason: str = ""


class TaskSpec(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: TaskId
    engagement_id: EngagementId
    backend: SandboxBackend
    image_digest: str = Field(pattern=PINNED_IMAGE)
    command: tuple[str, ...]
    resources: SandboxResources = SandboxResources()
    timeout_seconds: float = Field(30, ge=1, le=3600)
    network: NetworkProfile = NetworkProfile()
    input_artifacts: tuple[ArtifactRef, ...] = ()
    secret_refs: tuple[SecretRef, ...] = ()
    memory_id: UUID | None = None
    tool_name: str | None = None
    tool_version: str | None = None
    output_parser: str = "none"
    created_at: datetime

    @field_validator("network", mode="before")
    @classmethod
    def legacy_network(cls, value: object) -> object:
        return {"mode": value} if isinstance(value, str) else value

    @model_validator(mode="after")
    def validate_task(self) -> TaskSpec:
        if not self.command or any(not item for item in self.command):
            raise ValueError("Sandbox command must not be empty")
        for artifact in self.input_artifacts:
            if artifact.engagement_id != self.engagement_id:
                raise ValueError("Input artifact belongs to another engagement")
        for reference in self.secret_refs:
            if reference.engagement_id != self.engagement_id:
                raise ValueError("Secret belongs to another engagement")
        if (self.tool_name is None) != (self.tool_version is None):
            raise ValueError("Tool name and version must be set together")
        if self.output_parser not in {"none", "nuclei-jsonl", "nmap-xml", "httpx-jsonl", "ffuf-json"}:
            raise ValueError("Unsupported tool output parser")
        return self

    @property
    def fingerprint(self) -> Fingerprint:
        return Fingerprint.create(
            "dnoscanner.sandbox.task.v1",
            {
                "backend": self.backend.value,
                "image_digest": self.image_digest,
                "command": self.command,
                "resources": self.resources.model_dump(mode="json"),
                "timeout_seconds": self.timeout_seconds,
                "network": self.network.model_dump(mode="json"),
                "input_artifacts": [item.sha256.value for item in self.input_artifacts],
                "secret_refs": [item.key for item in self.secret_refs],
                "memory_id": str(self.memory_id) if self.memory_id else None,
                "tool_name": self.tool_name,
                "tool_version": self.tool_version,
                "output_parser": self.output_parser,
            },
        )


class SandboxCapabilities(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    backend: SandboxBackend
    hardened: bool
    artifacts: bool = True
    secrets: bool = True
    network: bool = False
    persistent_memory: bool = False


class SandboxStatus(StrEnum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    UNKNOWN = "unknown"


class SandboxOutput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    payload: bytes
    media_type: str = "application/octet-stream"


class SandboxResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    status: SandboxStatus
    exit_code: int | None = None
    stdout: bytes = b""
    stderr: bytes = b""
    outputs: tuple[SandboxOutput, ...] = ()
    receipt: str
    duration_ms: int = Field(ge=0)
    output_truncated: bool = False
    network_requests: tuple[NetworkRequestRecord, ...] = ()
    reason: str = ""
