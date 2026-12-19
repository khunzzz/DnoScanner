from __future__ import annotations

from pathlib import Path
from typing import Protocol

from dnoscanner.contracts.source import SourceAnalysis, SourceArchive


class SourceProvider(Protocol):
    async def snapshot(self, root: Path) -> SourceArchive: ...


class SourceAnalyzer(Protocol):
    def analyze(self, payload: bytes) -> SourceAnalysis: ...
