from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import json
import socket
import sys
import tempfile
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from playwright.async_api import Route, async_playwright
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

OriginTuple = tuple[str, str, int]


def _origin(value: str) -> OriginTuple:
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("Browser URL must use HTTP(S)")
    return parsed.scheme, parsed.hostname.lower(), parsed.port or (443 if parsed.scheme == "https" else 80)


def _key(origin: OriginTuple) -> str:
    scheme, host, port = origin
    rendered = f"[{host}]" if ":" in host else host
    return f"{scheme}://{rendered}:{port}"


def _assert_active(scope: dict[str, Any]) -> None:
    now = datetime.now(UTC)
    for field in ("revoked_at", "expires_at"):
        value = scope.get(field)
        if isinstance(value, str) and datetime.fromisoformat(value.replace("Z", "+00:00")) <= now:
            raise ValueError("Browser scope is no longer active")


async def _resolve(origin: OriginTuple, networks: tuple[str, ...]) -> str:
    records = await asyncio.to_thread(socket.getaddrinfo, origin[1], origin[2], 0, socket.SOCK_STREAM)
    allowed = [ipaddress.ip_network(value) for value in networks]
    for _family, _type, _protocol, _canonical, sockaddr in records:
        address = ipaddress.ip_address(sockaddr[0])
        if not allowed or any(address in network for network in allowed):
            return str(address)
    raise ValueError("No browser target address is allowed")


async def _network(scope: dict[str, Any], url: str) -> tuple[list[str], set[str]]:
    _assert_active(scope)
    origin = _origin(url)
    rules: list[str] = []
    pinned: set[str] = set()
    for value in scope["origins"]:
        scoped = _origin(_key((value["scheme"], value["host"], value["port"])))
        try:
            address = await _resolve(scoped, tuple(scope["networks"]))
        except (OSError, ValueError):
            if scoped == origin:
                raise
            continue
        pinned.add(scoped[1])
        try:
            ipaddress.ip_address(scoped[1])
        except ValueError:
            rules.append(f"MAP {scoped[1]} {address}")
    return rules, pinned


def _guard(
    scope: dict[str, Any],
    max_requests: int,
    pinned: set[str],
) -> tuple[Callable[[Route], Awaitable[None]], Callable[[], int]]:
    count = 0
    allowed = {_key((item["scheme"], item["host"], item["port"])) for item in scope["origins"]}

    async def guard(route: Route) -> None:
        nonlocal count
        try:
            origin = _origin(route.request.url)
            _assert_active(scope)
        except ValueError:
            await route.abort()
            return
        if origin[1] not in pinned or _key(origin) not in allowed or count >= max_requests:
            await route.abort()
            return
        count += 1
        await route.continue_()

    return guard, lambda: count


async def capture(request: dict[str, Any]) -> dict[str, Any]:
    scope = request["scope"]
    rules, pinned = await _network(scope, request["url"])
    args = ["--disable-dev-shm-usage"]
    if rules:
        args.append(f"--host-resolver-rules={','.join(rules)}")
    console: list[dict[str, str]] = []
    page_errors: list[str] = []
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True, args=args)
        try:
            context = await browser.new_context(storage_state=request["storage_state"] or None)
            if request["trace"]:
                await context.tracing.start(screenshots=True, snapshots=True, sources=True)
            guard, request_count = _guard(scope, request["max_requests"], pinned)
            await context.route("**/*", guard)
            page = await context.new_page()
            page.on(
                "console",
                lambda message: console.append(
                    {
                        "type": message.type,
                        "text": message.text,
                        "location_url": message.location.get("url", ""),
                    }
                ),
            )
            page.on("pageerror", lambda error: page_errors.append(str(error)))
            response = await page.goto(
                request["url"],
                wait_until="domcontentloaded",
                timeout=request["timeout_seconds"] * 1000,
            )
            with contextlib.suppress(PlaywrightTimeoutError):
                await page.wait_for_load_state("networkidle", timeout=2000)
            screenshot = await page.screenshot(full_page=request["full_page"], type="png")
            dom = (await page.content()).encode("utf-8")
            trace = None
            if request["trace"]:
                with tempfile.TemporaryDirectory(prefix="dnoscanner-browser-") as directory:
                    path = Path(directory) / "trace.zip"
                    await context.tracing.stop(path=path)
                    trace = await asyncio.to_thread(path.read_bytes)
            return {
                "metadata": {
                    "console": console,
                    "page_errors": page_errors,
                    "final_url": page.url,
                    "title": await page.title(),
                    "status_code": response.status if response is not None else None,
                    "request_count": request_count(),
                    "target_build": (
                        await response.header_value("x-target-build") or "unknown"
                        if response is not None
                        else "unknown"
                    ),
                },
                "screenshot": screenshot,
                "dom": dom,
                "trace": trace,
            }
        finally:
            await browser.close()


def main() -> None:
    request = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    output = Path(sys.argv[2])
    result = asyncio.run(capture(request))
    (output / "result.json").write_text(json.dumps(result["metadata"]), encoding="utf-8")
    (output / "screenshot.png").write_bytes(result["screenshot"])
    (output / "dom.html").write_bytes(result["dom"])
    if result["trace"] is not None:
        (output / "trace.zip").write_bytes(result["trace"])


if __name__ == "__main__":
    main()
