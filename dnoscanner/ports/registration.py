from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Protocol

from dnoscanner.contracts.mailbox import MailChallenge
from dnoscanner.contracts.registration import RegistrationBrowserResult, RegistrationRequest


class RegistrationBrowser(Protocol):
    async def register(
        self,
        request: RegistrationRequest,
        challenge: Callable[[], Awaitable[MailChallenge]],
    ) -> RegistrationBrowserResult: ...
