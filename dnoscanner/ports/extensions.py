from __future__ import annotations

from typing import Protocol

from dnoscanner.contracts.extensions import ExtensionHealth, ExtensionManifest


class Extension(Protocol):
    def manifest(self) -> ExtensionManifest: ...

    async def health(self) -> ExtensionHealth: ...
