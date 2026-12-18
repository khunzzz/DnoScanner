from __future__ import annotations

from typing import Any, TypeVar

from pydantic import TypeAdapter

T = TypeVar("T")


class DomainCodec[T]:
    def __init__(self, model_type: type[T]) -> None:
        self._adapter = TypeAdapter(model_type)

    def dump(self, value: T) -> dict[str, Any]:
        payload = self._adapter.dump_python(value, mode="json")
        if not isinstance(payload, dict):
            raise TypeError("Domain aggregate must serialize to a JSON object")
        return payload

    def load(self, payload: object) -> T:
        return self._adapter.validate_python(payload)
