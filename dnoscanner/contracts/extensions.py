from __future__ import annotations

import json
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, field_validator

from dnoscanner.contracts.sandbox import NetworkProfile, SandboxBackend
from dnoscanner.domain.common import canonical_json


class CompatibilityRange(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    minimum_core: str = "0.1.0"
    maximum_core: str | None = None

    def includes(self, core_version: str) -> bool:
        current = _version(core_version)
        return _version(self.minimum_core) <= current and (
            self.maximum_core is None or current < _version(self.maximum_core)
        )


class ResourceNeeds(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    cpu_milli: int = Field(1000, ge=1)
    memory_mb: int = Field(512, ge=1)
    storage_mb: int = Field(1024, ge=0)
    network: bool = False


class ToolExecution(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    backend: SandboxBackend = SandboxBackend.GVISOR
    command: tuple[str, ...]
    output_parser: str = "none"
    output_name: str = "result.txt"
    network: NetworkProfile = NetworkProfile()
    timeout_seconds: float = Field(60, ge=1, le=3600)
    side_effecting: bool = False

    @field_validator("command")
    @classmethod
    def validate_command(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if not value or any(not item or "\x00" in item for item in value):
            raise ValueError("Tool command must be non-empty")
        return value

    @field_validator("output_name")
    @classmethod
    def validate_output_name(cls, value: str) -> str:
        if not value or value in {".", ".."} or "/" in value or "\\" in value:
            raise ValueError("Tool output name must be a file name")
        return value

    @field_validator("output_parser")
    @classmethod
    def validate_parser(cls, value: str) -> str:
        allowed = {"none", "nuclei-jsonl", "nmap-xml", "httpx-jsonl", "ffuf-json"}
        if value not in allowed:
            raise ValueError(f"Unsupported tool output parser: {value}")
        return value


class ExtensionManifest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    api_version: int = Field(ge=1)
    name: str = Field(pattern=r"^[a-z][a-z0-9._-]+$")
    version: str
    capabilities: tuple[str, ...]
    input_schema_json: str
    output_schema_json: str
    validation_command: tuple[str, ...] = ("extension-check", "--offline")
    canary_command: tuple[str, ...] = ("extension-check", "--canary")
    resources: ResourceNeeds = Field(default_factory=ResourceNeeds)
    platforms: tuple[str, ...]
    image_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    compatibility: CompatibilityRange = Field(default_factory=CompatibilityRange)
    execution: ToolExecution | None = None

    @field_validator("version")
    @classmethod
    def validate_version(cls, value: str) -> str:
        _version(value)
        return value

    @field_validator("capabilities", "platforms")
    @classmethod
    def validate_unique(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if not value or len(set(value)) != len(value):
            raise ValueError("Extension capabilities and platforms must be unique and non-empty")
        return value

    @field_validator("validation_command", "canary_command")
    @classmethod
    def validate_command(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if not value or any(not item or "\x00" in item for item in value):
            raise ValueError("Extension validation commands must be non-empty")
        return value

    @field_validator("input_schema_json", "output_schema_json")
    @classmethod
    def validate_schema(cls, value: str) -> str:
        try:
            schema = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError("Extension schema must be valid JSON") from exc
        if not isinstance(schema, dict) or canonical_json(schema) != value:
            raise ValueError("Extension schema must be a canonical JSON object")
        return value

    def compatible_with(self, core_version: str) -> bool:
        return self.compatibility.includes(core_version)


class HealthStatus(StrEnum):
    HEALTHY = "healthy"
    DEGRADED = "degraded"
    UNAVAILABLE = "unavailable"


class ExtensionHealth(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    status: HealthStatus
    detail: str = ""


def _version(value: str) -> tuple[int, int, int]:
    try:
        parts = tuple(int(part) for part in value.split("."))
    except ValueError as exc:
        raise ValueError(f"Invalid semantic version: {value}") from exc
    if len(parts) != 3 or any(part < 0 for part in parts):
        raise ValueError(f"Invalid semantic version: {value}")
    return parts
