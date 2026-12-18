from __future__ import annotations

import base64
import json
from urllib.parse import unquote

from dnoscanner.contracts.web import SourceMapDocument, SourceMapSource


class SourceMapError(ValueError):
    pass


class JsonSourceMapParser:
    def __init__(self, *, max_bytes: int = 20_000_000) -> None:
        self._max_bytes = max_bytes

    def parse(self, payload: bytes) -> SourceMapDocument:
        if len(payload) > self._max_bytes:
            raise SourceMapError(f"Source map exceeds {self._max_bytes} bytes")
        try:
            value = json.loads(payload)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SourceMapError(f"Invalid source map JSON: {exc}") from exc
        if not isinstance(value, dict) or value.get("version") != 3:
            raise SourceMapError("Source map version must be 3")
        sources = value.get("sources")
        mappings = value.get("mappings")
        if not isinstance(sources, list) or not all(isinstance(item, str) for item in sources):
            raise SourceMapError("Source map sources must be strings")
        if not isinstance(mappings, str):
            raise SourceMapError("Source map mappings must be a string")
        contents = value.get("sourcesContent", [])
        if not isinstance(contents, list) or len(contents) not in {0, len(sources)}:
            raise SourceMapError("sourcesContent must be empty or match sources")
        if any(content is not None and not isinstance(content, str) for content in contents):
            raise SourceMapError("sourcesContent entries must be strings or null")
        names = value.get("names", [])
        if not isinstance(names, list) or not all(isinstance(item, str) for item in names):
            raise SourceMapError("Source map names must be strings")
        return SourceMapDocument(
            version=3,
            sources=tuple(
                SourceMapSource(name=name, content=contents[index] if contents else None)
                for index, name in enumerate(sources)
            ),
            names=tuple(names),
        )

    def inline(self, payload: bytes) -> bytes | None:
        return inline_source_map(payload)


def inline_source_map(payload: bytes) -> bytes | None:
    marker = b"sourceMappingURL=data:application/json"
    for line in payload.splitlines():
        position = line.find(marker)
        if position < 0:
            continue
        encoded = line[position + len(marker) :].strip().rstrip(b"*/").strip()
        if encoded.startswith(b";base64,"):
            encoded = encoded[8:]
        elif encoded.startswith(b","):
            return unquote(encoded[1:].decode("ascii")).encode("utf-8")
        else:
            continue
        try:
            return base64.b64decode(encoded, validate=True)
        except (ValueError, UnicodeError) as exc:
            raise SourceMapError("Invalid inline source map encoding") from exc
    return None
