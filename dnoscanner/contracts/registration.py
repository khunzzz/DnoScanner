from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from dnoscanner.domain.engagement import Scope

from .browser import BrowserCapture


class RegistrationSelectors(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    email: str = "input[type=email]"
    password: str = "input[type=password]"  # noqa: S105
    submit: str = "button[type=submit]"
    otp: str = "input[name=otp]"
    success: str = ""
    captcha: str = "iframe[src*='captcha']"


class RegistrationRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    url: str
    role: str
    email: str
    password: str
    scope: Scope
    selectors: RegistrationSelectors = RegistrationSelectors()
    timeout_seconds: float = Field(30, ge=1, le=3600)
    max_requests: int = Field(50, ge=1, le=1000)


class RegistrationBrowserResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    capture: BrowserCapture
    storage_state: dict[str, Any]
    success: bool
