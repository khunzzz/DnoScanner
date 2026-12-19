from __future__ import annotations

from typing import Protocol

from dnoscanner.contracts.extensions import ExtensionHealth, ExtensionManifest


class Extension(Protocol):
    def manifest(self) -> ExtensionManifest: ...

    async def health(self) -> ExtensionHealth: ...


class ExtensionChecks(Protocol):
    async def offline(self, manifest: ExtensionManifest) -> None: ...

    async def sandbox(self, manifest: ExtensionManifest) -> None: ...

    async def canary(self, manifest: ExtensionManifest) -> None: ...
