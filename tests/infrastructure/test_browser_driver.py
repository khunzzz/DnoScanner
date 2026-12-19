from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from dnoscanner.infrastructure.browser.sandbox_driver import _assert_active, _guard, _key, _network, _origin, _resolve


class FakeRoute:
    def __init__(self, url: str) -> None:
        self.request = SimpleNamespace(url=url)
        self.outcome = ""

    async def abort(self) -> None:
        self.outcome = "aborted"

    async def continue_(self) -> None:
        self.outcome = "continued"


def test_browser_driver_origin_and_scope_validation() -> None:
    origin = _origin("https://Example.com/account")

    assert origin == ("https", "example.com", 443)
    assert _key(origin) == "https://example.com:443"
    with pytest.raises(ValueError, match="HTTP"):
        _origin("file:///etc/passwd")

    scope = {
        "expires_at": (datetime.now(UTC) + timedelta(minutes=1)).isoformat(),
        "revoked_at": None,
    }
    _assert_active(scope)
    scope["expires_at"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    with pytest.raises(ValueError, match="no longer active"):
        _assert_active(scope)


@pytest.mark.asyncio
async def test_browser_driver_resolve_respects_allowed_networks() -> None:
    origin = _origin("http://127.0.0.1:8080")

    assert await _resolve(origin, ("127.0.0.0/8",)) == "127.0.0.1"
    with pytest.raises(ValueError, match="allowed"):
        await _resolve(origin, ("192.0.2.0/24",))


@pytest.mark.asyncio
async def test_browser_driver_route_guard_is_scoped_and_bounded() -> None:
    scope = {
        "origins": [{"scheme": "http", "host": "127.0.0.1", "port": 8080}],
        "expires_at": None,
        "revoked_at": None,
    }
    guard, count = _guard(scope, 1, {"127.0.0.1"})
    allowed = FakeRoute("http://127.0.0.1:8080/account")
    outside = FakeRoute("http://192.0.2.1:8080/outside")
    repeated = FakeRoute("http://127.0.0.1:8080/again")
    invalid = FakeRoute("file:///etc/passwd")

    await guard(allowed)
    await guard(outside)
    await guard(repeated)
    await guard(invalid)

    assert allowed.outcome == "continued"
    assert outside.outcome == "aborted"
    assert repeated.outcome == "aborted"
    assert invalid.outcome == "aborted"
    assert count() == 1


@pytest.mark.asyncio
async def test_browser_driver_builds_scoped_host_resolver_rules() -> None:
    scope = {
        "origins": [
            {"scheme": "http", "host": "localhost", "port": 8080},
            {"scheme": "http", "host": "127.0.0.2", "port": 8080},
        ],
        "networks": ["127.0.0.0/8", "::1/128"],
        "expires_at": None,
        "revoked_at": None,
    }

    rules, pinned = await _network(scope, "http://localhost:8080/account")

    assert pinned == {"localhost", "127.0.0.2"}
    assert len(rules) == 1
    assert rules[0].startswith("MAP localhost ")


@pytest.mark.asyncio
async def test_browser_driver_skips_unavailable_non_target_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    import dnoscanner.infrastructure.browser.sandbox_driver as driver

    async def resolve(origin, networks):
        if origin[1] == "unavailable.test":
            raise OSError("DNS unavailable")
        return "127.0.0.1"

    monkeypatch.setattr(driver, "_resolve", resolve)
    scope = {
        "origins": [
            {"scheme": "http", "host": "localhost", "port": 8080},
            {"scheme": "http", "host": "unavailable.test", "port": 8080},
        ],
        "networks": ["127.0.0.0/8"],
        "expires_at": None,
        "revoked_at": None,
    }

    rules, pinned = await driver._network(scope, "http://localhost:8080")

    assert pinned == {"localhost"}
    assert rules == ["MAP localhost 127.0.0.1"]


def test_browser_driver_main_writes_bounded_output_set(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    import dnoscanner.infrastructure.browser.sandbox_driver as driver

    request = tmp_path / "request.json"
    output = tmp_path / "outputs"
    output.mkdir()
    request.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(driver.sys, "argv", ["driver", str(request), str(output)])
    result = {
        "metadata": {"title": "ok"},
        "screenshot": b"png",
        "dom": b"dom",
        "trace": b"trace",
    }

    def fake_run(coroutine):
        coroutine.close()
        return result

    monkeypatch.setattr(driver.asyncio, "run", fake_run)

    driver.main()

    assert (output / "result.json").read_bytes() == b'{"title": "ok"}'
    assert (output / "screenshot.png").read_bytes() == b"png"
    assert (output / "dom.html").read_bytes() == b"dom"
    assert (output / "trace.zip").read_bytes() == b"trace"
