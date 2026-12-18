from __future__ import annotations

import json

from pydantic import ValidationError

from dnoscanner.contracts.har import HarDocument


class HarImportError(ValueError):
    pass


class HarJsonParser:
    def __init__(
        self, *, max_bytes: int = 20_000_000, max_entries: int = 10_000, max_body_bytes: int = 2_000_000
    ) -> None:
        if max_bytes < 1 or max_entries < 1 or max_body_bytes < 1:
            raise ValueError("HAR limits must be positive")
        self._max_bytes = max_bytes
        self._max_entries = max_entries
        self._max_body_bytes = max_body_bytes

    @property
    def max_bytes(self) -> int:
        return self._max_bytes

    def parse(self, payload: bytes) -> HarDocument:
        if len(payload) > self._max_bytes:
            raise HarImportError(f"HAR exceeds {self._max_bytes} bytes")
        try:
            document = HarDocument.model_validate_json(payload)
        except (ValidationError, json.JSONDecodeError) as exc:
            raise HarImportError(f"Invalid HAR 1.2 document: {exc}") from exc
        if len(document.log.entries) > self._max_entries:
            raise HarImportError(f"HAR exceeds {self._max_entries} entries")
        for index, entry in enumerate(document.log.entries):
            body = entry.request.postData
            if body is not None and len(body.text.encode("utf-8")) > self._max_body_bytes:
                raise HarImportError(f"HAR entry {index} request body exceeds {self._max_body_bytes} bytes")
            if entry.response.content.text is not None:
                encoded = entry.response.content.text.encode("utf-8")
                if len(encoded) > self._max_body_bytes:
                    raise HarImportError(f"HAR entry {index} response body exceeds {self._max_body_bytes} bytes")
        return document
