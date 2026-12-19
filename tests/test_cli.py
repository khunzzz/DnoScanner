from __future__ import annotations

import pytest
from click.testing import CliRunner

from dnoscanner import __version__
from dnoscanner.cli import cli


def test_version() -> None:
    result = CliRunner().invoke(cli, ["--version"])

    assert result.exit_code == 0
    assert result.output.strip() == f"dnoscanner, version {__version__}"


def test_model_probe_help() -> None:
    result = CliRunner().invoke(cli, ["model", "doctor", "--help"])

    assert result.exit_code == 0
    assert "--probe" in result.output


def test_model_doctor_does_not_expose_api_key(monkeypatch) -> None:
    from dnoscanner.settings import get_settings

    monkeypatch.setenv("DNOSCANNER_AGENTS__ENABLED", "true")
    monkeypatch.setenv("DNOSCANNER_AGENTS__KIND", "kimi-subscription")
    monkeypatch.setenv("DNOSCANNER_AGENTS__MODEL", "k3.1-pro")
    monkeypatch.setenv("DNOSCANNER_AGENTS__API_KEY", "private-key")
    monkeypatch.setenv("DNOSCANNER_AGENTS__ALLOW_TARGET_DATA", "true")
    get_settings.cache_clear()
    result = CliRunner().invoke(cli, ["model", "doctor"])
    get_settings.cache_clear()

    assert result.exit_code == 0
    assert "kimi-subscription" in result.output
    assert "private-key" not in result.output


def test_freehand_help() -> None:
    result = CliRunner().invoke(cli, ["freehand", "run", "--help"])

    assert result.exit_code == 0
    assert "--authorized" in result.output


def test_plan_round_help() -> None:
    result = CliRunner().invoke(cli, ["plan", "round", "--help"])

    assert result.exit_code == 0
    assert "--shadow" in result.output


def test_run_watch_help() -> None:
    result = CliRunner().invoke(cli, ["run", "watch", "--help"])

    assert result.exit_code == 0
    assert "--once" in result.output


def test_sandbox_help() -> None:
    result = CliRunner().invoke(cli, ["sandbox", "run", "--help"])

    assert result.exit_code == 0
    assert "--backend" in result.output


def test_browser_capture_help() -> None:
    result = CliRunner().invoke(cli, ["browser", "capture", "--help"])

    assert result.exit_code == 0
    assert "--trace" in result.output


def test_caido_help() -> None:
    result = CliRunner().invoke(cli, ["caido", "findings", "export", "--help"])

    assert result.exit_code == 0
    assert "--request-id" in result.output


def test_web_analysis_help() -> None:
    result = CliRunner().invoke(cli, ["web", "analyze-js", "--help"])

    assert result.exit_code == 0
    assert "--source-map" in result.output


def test_findings_and_engagement_report_help() -> None:
    for command in (
        ["finding", "submit", "--help"],
        ["finding", "list", "--help"],
        ["finding", "validate", "--help"],
        ["finding", "retest", "--help"],
        ["engagement", "report", "--help"],
        ["tool", "install", "--help"],
        ["tool", "run", "--help"],
        ["target-profile", "refresh", "--help"],
    ):
        result = CliRunner().invoke(cli, command)
        assert result.exit_code == 0


def test_doctor() -> None:
    result = CliRunner().invoke(cli, ["doctor"])

    assert result.exit_code == 0
    assert result.output.strip() == "DnoScanner runtime is ready"


def test_register_help() -> None:
    result = CliRunner().invoke(cli, ["register", "run", "--help"])

    assert result.exit_code == 0
    assert "--role" in result.output


def test_outbox_help() -> None:
    result = CliRunner().invoke(cli, ["outbox", "retry", "--help"])

    assert result.exit_code == 0
    assert "EVENT_ID" in result.output


def test_knowledge_and_domain_pack_help() -> None:
    for command in (["knowledge", "search", "--help"], ["domain-pack", "install", "--help"]):
        result = CliRunner().invoke(cli, command)
        assert result.exit_code == 0


@pytest.mark.asyncio
async def test_temporal_client_uses_pydantic_converter(monkeypatch: pytest.MonkeyPatch) -> None:
    from temporalio.client import Client
    from temporalio.contrib.pydantic import pydantic_data_converter

    from dnoscanner.cli_support import CliState, _temporal_client
    from dnoscanner.settings import CoreSettings

    captured = {}
    client = object()

    async def connect(*args, **kwargs):
        captured.update(kwargs)
        return client

    monkeypatch.setattr(Client, "connect", connect)
    state = CliState(CoreSettings(), None, None, False)

    assert await _temporal_client(state) is client
    assert captured["data_converter"] is pydantic_data_converter
