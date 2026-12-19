from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

from dnoscanner.domain.source import SourceSnapshot


class RouteFact(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    method: str
    path: str
    handler: str
    file: str
    line: int = Field(ge=1)


class CallFact(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    caller: str
    callee: str
    file: str
    line: int = Field(ge=1)


class SymbolKind(StrEnum):
    FUNCTION = "function"
    CLASS = "class"


class SymbolFact(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    kind: SymbolKind
    file: str
    line: int = Field(ge=1)


class DataFlowFact(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    source: str
    sink: str
    variable: str
    file: str
    line: int = Field(ge=1)


class SourceAnalysis(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    files: tuple[str, ...] = ()
    routes: tuple[RouteFact, ...] = ()
    calls: tuple[CallFact, ...] = ()
    symbols: tuple[SymbolFact, ...] = ()
    dataflows: tuple[DataFlowFact, ...] = ()


class SourceArchive(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    payload: bytes
    file_count: int = Field(ge=1)


class SourceImportResult(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    snapshot: SourceSnapshot
    analysis: SourceAnalysis
    duplicate: bool = False
