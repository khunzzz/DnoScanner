from __future__ import annotations

import contextlib
import ipaddress
import tempfile
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

from playwright.async_api import Route, StorageState, async_playwright
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from dnoscanner.contracts.browser import BrowserCapture, BrowserCaptureRequest, BrowserLogEntry
from dnoscanner.domain.common import utc_now
from dnoscanner.domain.engagement import Origin
from dnoscanner.infrastructure.execution.scoped import ScopeResolver


def _origin(value: str) -> Origin:
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or parsed.hostname is None:
        raise ValueError("Browser URL must use HTTP(S)")
    return Origin(
        parsed.scheme,
        parsed.hostname.lower(),
        parsed.port or (443 if parsed.scheme == "https" else 80),
    )


class PlaywrightBrowserEngine:
    def __init__(self, *, headless: bool = True, resolver: ScopeResolver | None = None) -> None:
        self._headless = headless
        self._resolver = resolver or ScopeResolver()

    async def capture(self, request: BrowserCaptureRequest) -> BrowserCapture:
        origin = _origin(request.url)
        rules: list[str] = []
        pinned_hosts: set[str] = set()
        for scoped_origin in request.scope.origins:
            try:
                endpoint = await self._resolver.resolve(request.scope, scoped_origin, utc_now())
            except Exception:
                if scoped_origin == origin:
                    raise
                continue
            pinned_hosts.add(scoped_origin.host)
            try:
                ipaddress.ip_address(scoped_origin.host)
            except ValueError:
                rules.append(f"MAP {scoped_origin.host} {endpoint.ip}")
        args = ["--disable-dev-shm-usage"]
        if rules:
            args.append(f"--host-resolver-rules={','.join(rules)}")
        console: list[BrowserLogEntry] = []
        page_errors: list[str] = []
        request_count = 0

        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=self._headless, args=args)
            try:
                context = await browser.new_context(
                    storage_state=cast(StorageState, request.storage_state) if request.storage_state else None
                )
                if request.trace:
                    await context.tracing.start(screenshots=True, snapshots=True, sources=True)

                async def guard(route: Route) -> None:
                    nonlocal request_count
                    try:
                        request_origin = _origin(route.request.url)
                    except ValueError:
                        await route.abort()
                        return
                    if (
                        request_origin.host not in pinned_hosts
                        or not request.scope.allows_origin(request_origin, utc_now())
                        or request_count >= request.max_requests
                    ):
                        await route.abort()
                        return
                    request_count += 1
                    await route.continue_()

                await context.route("**/*", guard)
                page = await context.new_page()
                page.on(
                    "console",
                    lambda message: console.append(
                        BrowserLogEntry(
                            type=message.type,
                            text=message.text,
                            location_url=message.location.get("url", ""),
                        )
                    ),
                )
                page.on("pageerror", lambda error: page_errors.append(str(error)))
                response = await page.goto(
                    request.url,
                    wait_until="domcontentloaded",
                    timeout=request.timeout_seconds * 1000,
                )
                with contextlib.suppress(PlaywrightTimeoutError):
                    await page.wait_for_load_state("networkidle", timeout=2000)
                screenshot = await page.screenshot(full_page=request.full_page, type="png")
                dom = (await page.content()).encode("utf-8")
                title = await page.title()
                final_url = page.url
                status_code = response.status if response is not None else None
                target_build = "unknown"
                if response is not None:
                    target_build = await response.header_value("x-target-build") or "unknown"
                trace = None
                if request.trace:
                    with tempfile.TemporaryDirectory(prefix="dnoscanner-browser-") as directory:
                        path = Path(directory) / "trace.zip"
                        await context.tracing.stop(path=path)
                        trace = path.read_bytes()
                return BrowserCapture(
                    screenshot=screenshot,
                    dom=dom,
                    console=tuple(console),
                    page_errors=tuple(page_errors),
                    trace=trace,
                    final_url=final_url,
                    title=title,
                    status_code=status_code,
                    request_count=request_count,
                    target_build=target_build,
                )
            finally:
                await browser.close()
