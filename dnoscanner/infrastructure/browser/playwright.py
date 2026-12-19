from __future__ import annotations

import contextlib
import ipaddress
import tempfile
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import cast
from urllib.parse import urlsplit

from playwright.async_api import Route, StorageState, async_playwright
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from dnoscanner.contracts.browser import BrowserCapture, BrowserCaptureRequest, BrowserForm, BrowserLogEntry
from dnoscanner.contracts.mailbox import MailChallenge
from dnoscanner.contracts.registration import RegistrationBrowserResult, RegistrationRequest
from dnoscanner.domain.common import utc_now
from dnoscanner.domain.engagement import Origin, Scope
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

    async def _network(self, scope: Scope, url: str) -> tuple[list[str], set[str]]:
        origin = _origin(url)
        rules: list[str] = []
        pinned_hosts: set[str] = set()
        for scoped_origin in scope.origins:
            try:
                endpoint = await self._resolver.resolve(scope, scoped_origin, utc_now())
            except Exception:
                if scoped_origin == origin:
                    raise
                continue
            pinned_hosts.add(scoped_origin.host)
            try:
                ipaddress.ip_address(scoped_origin.host)
            except ValueError:
                rules.append(f"MAP {scoped_origin.host} {endpoint.ip}")
        return rules, pinned_hosts

    @staticmethod
    def _guard(
        scope: Scope, max_requests: int, pinned_hosts: set[str]
    ) -> tuple[Callable[[Route], Awaitable[None]], Callable[[], int]]:
        request_count = 0

        async def guard(route: Route) -> None:
            nonlocal request_count
            try:
                request_origin = _origin(route.request.url)
            except ValueError:
                await route.abort()
                return
            if (
                request_origin.host not in pinned_hosts
                or not scope.allows_origin(request_origin, utc_now())
                or request_count >= max_requests
            ):
                await route.abort()
                return
            request_count += 1
            await route.continue_()

        return guard, lambda: request_count

    async def capture(self, request: BrowserCaptureRequest) -> BrowserCapture:
        rules, pinned_hosts = await self._network(request.scope, request.url)
        args = ["--disable-dev-shm-usage"]
        if rules:
            args.append(f"--host-resolver-rules={','.join(rules)}")
        console: list[BrowserLogEntry] = []
        page_errors: list[str] = []
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=self._headless, args=args)
            try:
                context = await browser.new_context(
                    storage_state=cast(StorageState, request.storage_state) if request.storage_state else None
                )
                if request.trace:
                    await context.tracing.start(screenshots=True, snapshots=True, sources=True)

                guard, request_count = self._guard(request.scope, request.max_requests, pinned_hosts)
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
                surface = await page.evaluate(
                    """() => ({
                        links: Array.from(document.querySelectorAll('a[href]')).map(link => link.href),
                        forms: Array.from(document.forms).map(form => ({
                            action: form.action || window.location.href,
                            method: (form.method || 'get').toUpperCase(),
                            fields: Array.from(form.elements).map(element => element.name).filter(Boolean)
                        }))
                    })"""
                )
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
                    request_count=request_count(),
                    target_build=target_build,
                    links=tuple(item for item in surface["links"] if isinstance(item, str)),
                    forms=tuple(BrowserForm.model_validate(item) for item in surface["forms"]),
                )
            finally:
                await browser.close()

    async def register(
        self,
        request: RegistrationRequest,
        challenge: Callable[[], Awaitable[MailChallenge]],
    ) -> RegistrationBrowserResult:
        rules, pinned_hosts = await self._network(request.scope, request.url)
        args = ["--disable-dev-shm-usage"]
        if rules:
            args.append(f"--host-resolver-rules={','.join(rules)}")
        console: list[BrowserLogEntry] = []
        page_errors: list[str] = []
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=self._headless, args=args)
            try:
                context = await browser.new_context()
                guard, request_count = self._guard(request.scope, request.max_requests, pinned_hosts)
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
                await page.fill(request.selectors.email, request.email)
                await page.fill(request.selectors.password, request.password)
                await page.click(request.selectors.submit)
                if await page.locator(request.selectors.captcha).count():
                    raise RuntimeError("Registration requires operator takeover for CAPTCHA/anti-bot challenge")
                if await page.locator(request.selectors.otp).count():
                    challenge_result = await challenge()
                    if challenge_result.otp:
                        await page.fill(request.selectors.otp, challenge_result.otp)
                        await page.click(request.selectors.submit)
                    elif challenge_result.links:
                        await page.goto(challenge_result.links[0], wait_until="domcontentloaded")
                    else:
                        raise RuntimeError("Mailbox challenge contains neither OTP nor confirmation link")
                if request.selectors.success:
                    await page.locator(request.selectors.success).wait_for(
                        state="visible",
                        timeout=request.timeout_seconds * 1000,
                    )
                with contextlib.suppress(PlaywrightTimeoutError):
                    await page.wait_for_load_state("networkidle", timeout=2000)
                capture = BrowserCapture(
                    screenshot=await page.screenshot(full_page=True, type="png"),
                    dom=(await page.content()).encode("utf-8"),
                    console=tuple(console),
                    page_errors=tuple(page_errors),
                    final_url=page.url,
                    title=await page.title(),
                    status_code=response.status if response is not None else None,
                    request_count=request_count(),
                    target_build="unknown",
                )
                return RegistrationBrowserResult(
                    capture=capture,
                    storage_state=await context.storage_state(),
                    success=response is not None and response.status < 400,
                )
            finally:
                await browser.close()
