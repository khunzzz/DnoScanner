from __future__ import annotations

import pytest

from dnoscanner.application.extensions import ExtensionRegistry
from dnoscanner.contracts.extensions import CompatibilityRange, ExtensionManifest


def manifest() -> ExtensionManifest:
    return ExtensionManifest(
        api_version=1,
        name="http-tools",
        version="1.2.0",
        capabilities=("sandbox.shell", "traffic.read"),
        input_schema_json='{"type":"object"}',
        output_schema_json='{"type":"object"}',
        platforms=("linux/amd64",),
        image_digest="sha256:" + "a" * 64,
        compatibility=CompatibilityRange(minimum_core="0.1.0", maximum_core="0.2.0"),
    )


def test_registry_discovers_only_compatible_extensions() -> None:
    registry = ExtensionRegistry()
    registry.register(manifest())

    assert registry.discover("sandbox.shell", "0.1.5")
    assert registry.discover("sandbox.shell", "0.2.0") == ()
    assert registry.get("http-tools", "1.2.0", "0.1.5").name == "http-tools"
    with pytest.raises(ValueError, match="incompatible"):
        registry.get("http-tools", "1.2.0", "0.2.0")


def test_registry_rejects_duplicate_version() -> None:
    registry = ExtensionRegistry()
    registry.register(manifest())
    with pytest.raises(ValueError, match="already registered"):
        registry.register(manifest())
