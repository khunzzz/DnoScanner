from __future__ import annotations

import json
from pathlib import Path

import pytest

from dnoscanner.config import ConfigError, default_config, load_config, normalize_web_target


def test_default_config_requires_explicit_authorization(tmp_path: Path) -> None:
    path = tmp_path / "engagement.json"
    path.write_text(json.dumps(default_config()), encoding="utf-8")

    with pytest.raises(ConfigError, match="authorization_confirmed"):
        load_config(path)


def test_load_config_normalizes_targets_and_output_directory(tmp_path: Path) -> None:
    raw = default_config()
    raw.update(
        authorization_confirmed=True,
        web_targets=["HTTP://Example.COM", "http://example.com:80/"],
        allowed_cidrs=["127.0.0.1/32"],
    )
    path = tmp_path / "engagement.json"
    path.write_text(json.dumps(raw), encoding="utf-8")

    config = load_config(path)

    assert config.web_targets == ("http://example.com:80/",)
    assert config.allowed_cidrs == ("127.0.0.1/32",)
    assert config.output_dir == tmp_path / "runs"


@pytest.mark.parametrize(
    "target",
    [
        "file:///etc/passwd",
        "https://user:password@example.com",
        "https://example.com/path",
        "https://example.com/?query=value",
    ],
)
def test_web_target_rejects_unsafe_or_ambiguous_origins(target: str) -> None:
    with pytest.raises(ConfigError):
        normalize_web_target(target)


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("openrouter", "https://openrouter.ai/api/v1"),
        ("deepseek", "https://api.deepseek.com/v1"),
        ("glm", "https://open.bigmodel.cn/api/paas/v4"),
        ("kimi", "https://api.moonshot.cn/v1"),
        ("kimi-subscription", "https://api.kimi.com/coding/v1"),
        ("glm-subscription", "https://open.bigmodel.cn/api/coding/paas/v4"),
    ],
)
def test_provider_profiles(kind: str, expected: str) -> None:
    from dnoscanner.config import ProviderConfig

    config = ProviderConfig(
        enabled=True,
        kind=kind,
        model="configured-model",
        api_key="private-key",
        allow_target_data=True,
    )

    assert config.effective_base_url == expected
    assert "private-key" not in str(config)
    assert config.api_key_value == "private-key"


def test_provider_reads_api_key_from_explicit_file(tmp_path: Path) -> None:
    from dnoscanner.config import ProviderConfig

    key_file = tmp_path / "provider.key"
    key_file.write_text("test-key\n", encoding="utf-8")
    config = ProviderConfig(
        enabled=True,
        kind="openrouter",
        model="deepseek/deepseek-v4.1-flash",
        api_key_file=key_file,
        allow_target_data=True,
    )

    assert config.has_api_key
    assert config.api_key_value == "test-key"
    assert "test-key" not in str(config)

    with pytest.raises(ValueError, match="only one"):
        ProviderConfig(api_key="key", api_key_file=key_file)


def test_remote_provider_requires_explicit_data_consent() -> None:
    from dnoscanner.config import ProviderConfig

    with pytest.raises(ValueError, match="allow_target_data"):
        ProviderConfig(enabled=True, kind="openrouter", model="deepseek/deepseek-chat", api_key="key")


def test_kimi_subscription_supports_overseas_endpoint() -> None:
    from dnoscanner.config import ProviderConfig

    config = ProviderConfig(
        kind="kimi-subscription",
        base_url="https://api.kimi.ai/coding/v1",
        allow_target_data=True,
    )
    assert config.effective_base_url == "https://api.kimi.ai/coding/v1"
