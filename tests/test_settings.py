from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from dnoscanner.contracts.mailbox import MailboxKind
from dnoscanner.settings import BrowserMode, BrowserSettings, CoreSettings


def test_settings_read_nested_environment_and_mask_secrets(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("DNOSCANNER_DATABASE__DSN", "postgresql://user:private@db:5432/core")
    monkeypatch.setenv("DNOSCANNER_TEMPORAL__TASK_QUEUE", "core-tests")
    monkeypatch.setenv("DNOSCANNER_ARTIFACT_ROOT", str(tmp_path))
    monkeypatch.setenv("DNOSCANNER_CAIDO__TOKEN", "private-pat")

    settings = CoreSettings()

    assert settings.database.dsn.get_secret_value() == "postgresql://user:private@db:5432/core"
    assert "private" not in repr(settings)
    assert "private-pat" not in repr(settings)
    assert settings.caido.token is not None
    assert settings.caido.token.get_secret_value() == "private-pat"
    assert settings.temporal.task_queue == "core-tests"
    assert settings.mailbox.kind is MailboxKind.MAILPIT
    assert settings.artifact_root == tmp_path


def test_settings_parse_api_key_file_from_environment(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("DNOSCANNER_AGENTS__ENABLED", "true")
    monkeypatch.setenv("DNOSCANNER_AGENTS__KIND", "openrouter")
    monkeypatch.setenv("DNOSCANNER_AGENTS__MODEL", "deepseek/deepseek-v4.1-flash")
    monkeypatch.setenv("DNOSCANNER_AGENTS__API_KEY_FILE", str(tmp_path / "provider.key"))
    monkeypatch.setenv("DNOSCANNER_AGENTS__ALLOW_TARGET_DATA", "true")

    settings = CoreSettings()

    assert settings.agents.api_key_file == tmp_path / "provider.key"
    assert settings.agents.has_api_key


def test_settings_reject_unknown_explicit_keys() -> None:
    with pytest.raises(ValidationError, match="unexpected"):
        CoreSettings(**{"unexpected": "value"})


def test_mailbox_kind_is_a_closed_enum() -> None:
    with pytest.raises(ValidationError):
        CoreSettings(mailbox={"kind": "unknown"})


def test_browser_sandbox_requires_pinned_image_and_host_is_explicit() -> None:
    with pytest.raises(ValidationError, match="pinned image"):
        BrowserSettings(enabled=True)

    host = BrowserSettings(enabled=True, mode=BrowserMode.HOST)
    sandbox = BrowserSettings(enabled=True, image_digest="sha256:" + "a" * 64)

    assert host.mode is BrowserMode.HOST
    assert sandbox.mode is BrowserMode.SANDBOX
