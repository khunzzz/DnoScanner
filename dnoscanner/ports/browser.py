from __future__ import annotations

from typing import Protocol

from dnoscanner.contracts.browser import BrowserCapture, BrowserCaptureRequest


class BrowserEngine(Protocol):
    async def capture(self, request: BrowserCaptureRequest) -> BrowserCapture: ...
