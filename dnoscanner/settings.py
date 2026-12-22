from __future__ import annotations

from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .config import ProviderConfig
from .contracts.mailbox import MailboxKind
from .contracts.sandbox import SandboxBackend


class DatabaseSettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    dsn: SecretStr = SecretStr("postgresql://dnoscanner:dnoscanner@127.0.0.1:55433/dnoscanner")


class TemporalSettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    address: str = "127.0.0.1:7233"
    namespace: str = "default"
    task_queue: str = "dnoscanner-core"


class CaidoSettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    enabled: bool = False
    endpoint: str = "http://127.0.0.1:8080"
    proxy_url: str = "http://127.0.0.1:8080"
    token: SecretStr | None = None
    timeout_seconds: float = Field(5.0, gt=0, le=60)
    verify_tls: bool = True


class MailboxSettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    enabled: bool = False
    kind: MailboxKind = MailboxKind.MAILPIT
    endpoint: str = "http://127.0.0.1:8025"
    username: str = ""
    password: SecretStr | None = None
    email_domain: str = "test.local"


class BrowserMode(StrEnum):
    SANDBOX = "sandbox"
    HOST = "host"


class BrowserSettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    enabled: bool = False
    mode: BrowserMode = BrowserMode.SANDBOX
    backend: SandboxBackend = SandboxBackend.GVISOR
    image_digest: str = ""

    @model_validator(mode="after")
    def validate_image(self) -> BrowserSettings:
        if self.enabled and self.mode == BrowserMode.SANDBOX and not self.image_digest:
            raise ValueError("Sandboxed browser requires a pinned image digest")
        return self


class TelemetrySettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    metrics_endpoint: str | None = None
    service_name: str = "dnoscanner"
    export_interval_ms: int = Field(10_000, ge=100, le=300_000)
    log_level: str = "INFO"
    log_format: Literal["console", "json"] = "console"

    @field_validator("log_level")
    @classmethod
    def validate_log_level(cls, value: str) -> str:
        normalized = value.upper()
        if normalized not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            raise ValueError("log_level must be DEBUG, INFO, WARNING, ERROR or CRITICAL")
        return normalized


class OIDCSettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    jwks_url: str = ""
    issuer: str = ""
    audience: str = "dnoscanner"


class CoreSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="DNOSCANNER_",
        env_nested_delimiter="__",
        extra="forbid",
        frozen=True,
    )

    database: DatabaseSettings = DatabaseSettings()
    temporal: TemporalSettings = TemporalSettings()
    agents: ProviderConfig = ProviderConfig()
    caido: CaidoSettings = CaidoSettings()
    mailbox: MailboxSettings = MailboxSettings()
    browser: BrowserSettings = BrowserSettings()
    telemetry: TelemetrySettings = TelemetrySettings()
    oidc: OIDCSettings = OIDCSettings()
    artifact_root: Path = Path("runs/artifacts")
    vault_root: Path = Path("runs/vault")
    har_max_bytes: int = Field(20_000_000, ge=1, le=100_000_000)
    javascript_max_bytes: int = Field(20_000_000, ge=1, le=100_000_000)
    sandbox_proxy_image: str = (
        "python:3.12-bookworm@sha256:4209fae09a3e20afd863e528bfddc235da5fd5977983e1996cd54cc9a72e6267"
    )
    firecracker_executable: Path | None = None
    firecracker_executable_sha256: str | None = None
    firecracker_kernel: Path | None = None
    firecracker_kernel_sha256: str | None = None
    firecracker_rootfs: Path | None = None
    firecracker_rootfs_sha256: str | None = None
    firecracker_image_digest: str = (
        "python:3.12-bookworm@sha256:4209fae09a3e20afd863e528bfddc235da5fd5977983e1996cd54cc9a72e6267"
    )


@lru_cache(maxsize=1)
def get_settings() -> CoreSettings:
    return CoreSettings()
