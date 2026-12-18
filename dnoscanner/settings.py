from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from .config import ProviderConfig


class DatabaseSettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    dsn: SecretStr = SecretStr("postgresql://dnoscanner:dnoscanner@127.0.0.1:55433/dnoscanner")


class TemporalSettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    address: str = "127.0.0.1:7233"
    namespace: str = "default"
    task_queue: str = "dnoscanner-core"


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
