from __future__ import annotations

import pytest
from pydantic import BaseModel

from dnoscanner.infrastructure.postgres.codec import DomainCodec, SchemaCompatibilityError


class ToyAggregate(BaseModel):
    name: str
    enabled: bool


def test_domain_codec_applies_sequential_upcasters() -> None:
    codec = DomainCodec(ToyAggregate, schema_version=2, upcasters={1: lambda value: {**value, "enabled": True}})

    restored = codec.load({"name": "legacy"}, 1)

    assert restored == ToyAggregate(name="legacy", enabled=True)
    assert codec.dump(restored) == {"name": "legacy", "enabled": True}


def test_domain_codec_rejects_unknown_future_and_missing_upcaster() -> None:
    codec = DomainCodec(ToyAggregate, schema_version=2)

    with pytest.raises(SchemaCompatibilityError, match="No upcaster"):
        codec.load({"name": "legacy"}, 1)
    with pytest.raises(SchemaCompatibilityError, match="Unsupported"):
        codec.load({"name": "future", "enabled": True}, 3)
