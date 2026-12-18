from __future__ import annotations

from typing import Protocol

from dnoscanner.contracts.web import JavaScriptAnalysis, SourceMapDocument


class JavaScriptAnalyzer(Protocol):
    def analyze(self, payload: bytes) -> JavaScriptAnalysis: ...


class SourceMapParser(Protocol):
    def parse(self, payload: bytes) -> SourceMapDocument: ...

    def inline(self, payload: bytes) -> bytes | None: ...
