from __future__ import annotations

from dnoscanner.contracts.extensions import ExtensionManifest


class ExtensionRegistry:
    def __init__(self) -> None:
        self._manifests: dict[tuple[str, str], ExtensionManifest] = {}

    def register(self, manifest: ExtensionManifest) -> None:
        key = manifest.name, manifest.version
        if key in self._manifests:
            raise ValueError(f"Extension is already registered: {manifest.name}:{manifest.version}")
        self._manifests[key] = manifest

    def discover(self, capability: str, core_version: str) -> tuple[ExtensionManifest, ...]:
        return tuple(
            manifest
            for _, manifest in sorted(self._manifests.items())
            if capability in manifest.capabilities and manifest.compatible_with(core_version)
        )

    def get(self, name: str, version: str, core_version: str) -> ExtensionManifest:
        manifest = self._manifests[(name, version)]
        if not manifest.compatible_with(core_version):
            raise ValueError(f"Extension {name}:{version} is incompatible with core {core_version}")
        return manifest
