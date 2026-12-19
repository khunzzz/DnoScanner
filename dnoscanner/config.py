from __future__ import annotations

import ipaddress
from enum import StrEnum
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, field_validator, model_validator


class ConfigError(ValueError):
    pass


class ConfigModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)


class Limits(ConfigModel):
    max_requests: int = Field(120, ge=1, le=100_000)
    max_tasks: int = Field(250, ge=1, le=100_000)
    max_runtime_seconds: int = Field(180, ge=1, le=100_000)
    request_timeout_seconds: float = Field(5.0, ge=0.1, le=120.0)
    requests_per_second: float = Field(2.0, ge=0.1, le=120.0)
    max_response_bytes: int = Field(262_144, ge=1024, le=5_000_000)
    evidence_body_chars: int = Field(2000, ge=0, le=10_000)
    max_pages_per_origin: int = Field(20, ge=1, le=100_000)
    max_retries: int = Field(1, ge=1, le=100_000)
    error_threshold: int = Field(4, ge=1, le=100_000)


class LLMConfig(ConfigModel):
    enabled: bool = False
    endpoint: str = "http://127.0.0.1:11434"
    model: str = ""
    timeout_seconds: float = Field(60.0, ge=1.0, le=300.0)
    max_findings: int = Field(30, ge=1, le=100)

    @field_validator("endpoint")
    @classmethod
    def validate_endpoint(cls, value: str) -> str:
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("llm.endpoint must be an HTTP(S) URL")
        if parsed.path not in {"", "/"} or parsed.query or parsed.fragment or parsed.username:
            raise ValueError("llm.endpoint must be an origin without credentials or path")
        try:
            loopback = parsed.hostname == "localhost" or ipaddress.ip_address(parsed.hostname).is_loopback
        except ValueError:
            loopback = False
        if not loopback:
            raise ValueError("LLM endpoint must be local: localhost or a loopback IP")
        return value.rstrip("/")

    @model_validator(mode="after")
    def validate_model(self) -> LLMConfig:
        if self.enabled and not self.model.strip():
            raise ValueError("llm.model is required when LLM triage is enabled")
        return self


class EngagementConfig(ConfigModel):
    engagement: str = Field(pattern=r"^[a-zA-Z0-9._-]+$")
    authorization_confirmed: bool
    web_targets: tuple[str, ...] = ()
    tcp_targets: tuple[str, ...] = ()
    allowed_cidrs: tuple[str, ...] = ()
    output_dir: Path = Path("runs")
    limits: Limits = Limits()
    llm: LLMConfig = LLMConfig()

    @field_validator("web_targets", mode="before")
    @classmethod
    def normalize_web_targets(cls, value: object) -> object:
        if isinstance(value, list | tuple):
            return tuple(dict.fromkeys(normalize_web_target(item) for item in value))
        return value

    @field_validator("tcp_targets", mode="before")
    @classmethod
    def normalize_tcp_targets(cls, value: object) -> object:
        if isinstance(value, list | tuple):
            return tuple(dict.fromkeys(normalize_tcp_target(item) for item in value))
        return value

    @field_validator("allowed_cidrs", mode="before")
    @classmethod
    def normalize_cidrs(cls, value: object) -> object:
        if not isinstance(value, list | tuple):
            return value
        networks = []
        for item in value:
            if not isinstance(item, str):
                raise ValueError("allowed_cidrs entries must be strings")
            try:
                networks.append(str(ipaddress.ip_network(item, strict=False)))
            except ValueError as exc:
                raise ValueError(f"Invalid CIDR {item!r}") from exc
        return tuple(dict.fromkeys(networks))

    @model_validator(mode="after")
    def validate_targets(self) -> EngagementConfig:
        if not self.web_targets and not self.tcp_targets:
            raise ValueError("At least one web or TCP target is required")
        return self

    def snapshot(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


def _host_port(host: str, port: int) -> str:
    rendered = f"[{host}]" if ":" in host else host
    return f"{rendered}:{port}"


def normalize_web_target(value: object) -> str:
    if not isinstance(value, str):
        raise ConfigError("Web targets must be strings")
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError as exc:
        raise ConfigError(f"Invalid web target {value!r}: {exc}") from exc
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ConfigError(f"Web target must be an HTTP(S) origin: {value!r}")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ConfigError(f"Web target cannot contain credentials, query, or fragment: {value!r}")
    if parsed.path not in {"", "/"}:
        raise ConfigError(f"Web target must not contain a path: {value!r}")
    host = parsed.hostname.rstrip(".").lower()
    try:
        host = host.encode("idna").decode("ascii")
    except UnicodeError as exc:
        raise ConfigError(f"Invalid hostname in web target: {value!r}") from exc
    port = port or (443 if parsed.scheme == "https" else 80)
    return urlunsplit((parsed.scheme, _host_port(host, port), "/", "", ""))


def normalize_tcp_target(value: object) -> str:
    if not isinstance(value, str) or "/" in value or "@" in value:
        raise ConfigError(f"Invalid TCP target: {value!r}")
    try:
        parsed = urlsplit(f"//{value}")
        port = parsed.port
    except ValueError as exc:
        raise ConfigError(f"Invalid TCP target {value!r}: {exc}") from exc
    if not parsed.hostname or port is None or parsed.path:
        raise ConfigError(f"TCP target must use host:port syntax: {value!r}")
    host = parsed.hostname.rstrip(".").lower()
    return _host_port(host, port)


def load_config(path: str | Path, require_authorization: bool = True) -> EngagementConfig:
    config_path = Path(path).resolve()
    try:
        config = EngagementConfig.model_validate_json(config_path.read_bytes())
    except (OSError, ValidationError) as exc:
        raise ConfigError(f"Cannot load config {config_path}: {exc}") from exc
    if require_authorization and not config.authorization_confirmed:
        raise ConfigError("Set authorization_confirmed=true only for targets you are authorized to assess")
    output_dir = config.output_dir
    if not output_dir.is_absolute():
        output_dir = config_path.parent / output_dir
    return config.model_copy(update={"output_dir": output_dir.resolve()})


def default_config() -> dict[str, Any]:
    return EngagementConfig(
        engagement="local-lab",
        authorization_confirmed=False,
        web_targets=("http://127.0.0.1:8080",),
        allowed_cidrs=("127.0.0.0/8",),
    ).model_dump(mode="json")


class ProviderKind(StrEnum):
    LOCAL = "local"
    OPENROUTER = "openrouter"
    DEEPSEEK = "deepseek"
    GLM = "glm"
    KIMI = "kimi"
    KIMI_SUBSCRIPTION = "kimi-subscription"
    GLM_SUBSCRIPTION = "glm-subscription"


_PROVIDER_URLS = {
    ProviderKind.LOCAL: "http://127.0.0.1:11434/v1",
    ProviderKind.OPENROUTER: "https://openrouter.ai/api/v1",
    ProviderKind.DEEPSEEK: "https://api.deepseek.com/v1",
    ProviderKind.GLM: "https://open.bigmodel.cn/api/paas/v4",
    ProviderKind.KIMI: "https://api.moonshot.cn/v1",
    ProviderKind.KIMI_SUBSCRIPTION: "https://api.kimi.com/coding/v1",
    ProviderKind.GLM_SUBSCRIPTION: "https://open.bigmodel.cn/api/coding/paas/v4",
}


class ProviderConfig(ConfigModel):
    @field_validator("kind", mode="before")
    @classmethod
    def parse_kind(cls, value: object) -> object:
        return ProviderKind(value) if isinstance(value, str) else value

    @field_validator("api_key_file", mode="before")
    @classmethod
    def parse_api_key_file(cls, value: object) -> object:
        return Path(value) if isinstance(value, str) else value

    @field_validator("enabled", "allow_target_data", mode="before")
    @classmethod
    def parse_boolean(cls, value: object) -> object:
        if isinstance(value, str):
            if value.lower() in {"true", "1", "yes"}:
                return True
            if value.lower() in {"false", "0", "no"}:
                return False
        return value

    enabled: bool = False
    kind: ProviderKind = ProviderKind.LOCAL
    model: str = ""
    api_key: SecretStr | None = None
    api_key_file: Path | None = None
    base_url: str | None = None
    allow_target_data: bool = False

    @model_validator(mode="after")
    def validate_provider(self) -> ProviderConfig:
        if self.enabled and not self.model.strip():
            raise ValueError("agents.model is required when provider is enabled")
        if self.api_key is not None and self.api_key_file is not None:
            raise ValueError("Use only one of agents.api_key and agents.api_key_file")
        if self.enabled and self.kind != ProviderKind.LOCAL and not self.has_api_key:
            raise ValueError("agents.api_key or agents.api_key_file is required for remote providers")
        if self.enabled and self.kind != ProviderKind.LOCAL and not self.allow_target_data:
            raise ValueError("Remote providers require explicit allow_target_data=true")
        if self.base_url is not None:
            parsed = urlsplit(self.base_url)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.query or parsed.fragment:
                raise ValueError("Provider base_url must be an HTTP(S) base URL")
            if self.kind == ProviderKind.KIMI_SUBSCRIPTION:
                allowed = {
                    "api.kimi.com": "/coding/v1",
                    "api.kimi.ai": "/coding/v1",
                }
                if allowed.get(parsed.hostname) != parsed.path.rstrip("/"):
                    raise ValueError("Kimi subscription base_url must use the official coding endpoint")
            elif self.kind != ProviderKind.LOCAL:
                expected = urlsplit(_PROVIDER_URLS[self.kind])
                if (
                    parsed.scheme != "https"
                    or parsed.hostname != expected.hostname
                    or parsed.path.rstrip("/") != expected.path.rstrip("/")
                ):
                    raise ValueError("Custom base_url is allowed only for local or official subscription endpoints")
        return self

    @property
    def effective_base_url(self) -> str:
        return (self.base_url or _PROVIDER_URLS[self.kind]).rstrip("/")

    @property
    def has_api_key(self) -> bool:
        return self.api_key is not None or self.api_key_file is not None

    @property
    def api_key_value(self) -> str | None:
        if self.api_key is not None:
            return self.api_key.get_secret_value()
        if self.api_key_file is not None:
            value = self.api_key_file.expanduser().read_text(encoding="utf-8").strip()
            if not value:
                raise ValueError("agents.api_key_file is empty")
            return value
        return None
