from __future__ import annotations

from typing import Protocol

from dnoscanner.contracts.har import HarDocument


class HarParser(Protocol):
    @property
    def max_bytes(self) -> int: ...

    def parse(self, payload: bytes) -> HarDocument: ...
