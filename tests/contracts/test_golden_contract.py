from __future__ import annotations

from pathlib import Path

from dnoscanner.contracts.events import EventEnvelope


def test_engagement_started_v1_golden_contract_is_stable() -> None:
    fixture = Path(__file__).with_name("fixtures") / "engagement_started_v1.json"
    expected = fixture.read_bytes().rstrip(b"\n")

    event = EventEnvelope.model_validate_json(expected)

    assert event.to_canonical_bytes() == expected
    assert event.schema_version == 1
    assert event.aggregate_version == 4
    assert event.payload == {"state": "running"}


def test_traffic_recorded_v1_golden_contract_is_stable() -> None:
    fixture = Path(__file__).with_name("fixtures") / "traffic_recorded_v1.json"
    expected = fixture.read_bytes().rstrip(b"\n")

    event = EventEnvelope.model_validate_json(expected)

    assert event.to_canonical_bytes() == expected
    assert event.schema_version == 1
    assert event.payload["role"] == "user_a"
    assert "headers" not in event.payload and "body" not in event.payload


def test_browser_captured_v1_golden_contract_is_stable() -> None:
    fixture = Path(__file__).with_name("fixtures") / "browser_captured_v1.json"
    expected = fixture.read_bytes().rstrip(b"\n")

    event = EventEnvelope.model_validate_json(expected)

    assert event.to_canonical_bytes() == expected
    assert event.payload["trace"] is True
    assert "dom" not in event.payload and "console" not in event.payload


def test_sandbox_completed_v1_golden_contract_is_stable() -> None:
    fixture = Path(__file__).with_name("fixtures") / "sandbox_completed_v1.json"
    expected = fixture.read_bytes().rstrip(b"\n")

    event = EventEnvelope.model_validate_json(expected)

    assert event.to_canonical_bytes() == expected
    assert event.payload["status"] == "succeeded"
    assert "stdout" not in event.payload and "stderr" not in event.payload


def test_planning_shadow_completed_v1_golden_contract_is_stable() -> None:
    fixture = Path(__file__).with_name("fixtures") / "planning_shadow_completed_v1.json"
    expected = fixture.read_bytes().rstrip(b"\n")

    event = EventEnvelope.model_validate_json(expected)

    assert event.to_canonical_bytes() == expected
    assert event.payload["model_id"] == "shadow-test"
    assert "prompt" not in event.payload and "artifacts" not in event.payload


def test_freehand_completed_v1_golden_contract_is_stable() -> None:
    fixture = Path(__file__).with_name("fixtures") / "freehand_completed_v1.json"
    expected = fixture.read_bytes().rstrip(b"\n")

    event = EventEnvelope.model_validate_json(expected)

    assert event.to_canonical_bytes() == expected
    assert event.payload["actions"] == 2
    assert "stdout" not in event.payload and "memory" not in event.payload
