from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from dnoscanner.contracts.mailbox import MailboxKind
from dnoscanner.settings import CoreSettings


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


def test_settings_reject_unknown_explicit_keys() -> None:
    with pytest.raises(ValidationError, match="unexpected"):
        CoreSettings(**{"unexpected": "value"})


def test_mailbox_kind_is_a_closed_enum() -> None:
    with pytest.raises(ValidationError):
        CoreSettings(mailbox={"kind": "unknown"})
