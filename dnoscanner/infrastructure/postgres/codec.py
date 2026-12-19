from __future__ import annotations

from collections.abc import Callable
from typing import Any, TypeVar

from pydantic import TypeAdapter

T = TypeVar("T")


class SchemaCompatibilityError(RuntimeError):
    pass


class DomainCodec[T]:
    def __init__(
        self,
        model_type: type[T],
        *,
        schema_version: int = 1,
        upcasters: dict[int, Callable[[dict[str, Any]], dict[str, Any]]] | None = None,
    ) -> None:
        if schema_version < 1:
            raise ValueError("Schema version must be positive")
        self._adapter = TypeAdapter(model_type)
        self.schema_version = schema_version
        self._upcasters = upcasters or {}

    def dump(self, value: T) -> dict[str, Any]:
        payload = self._adapter.dump_python(value, mode="json")
        if not isinstance(payload, dict):
            raise TypeError("Domain aggregate must serialize to a JSON object")
        return payload

    def load(self, payload: object, schema_version: int = 1) -> T:
        if not isinstance(payload, dict):
            raise SchemaCompatibilityError("Persisted aggregate payload must be an object")
        if schema_version < 1 or schema_version > self.schema_version:
            raise SchemaCompatibilityError(f"Unsupported aggregate schema version: {schema_version}")
        value = payload
        version = schema_version
        while version < self.schema_version:
            upcaster = self._upcasters.get(version)
            if upcaster is None:
                raise SchemaCompatibilityError(f"No upcaster for aggregate schema version {version}")
            value = upcaster(value)
            if not isinstance(value, dict):
                raise SchemaCompatibilityError("Upcaster must return an object")
            version += 1
        return self._adapter.validate_python(value)
