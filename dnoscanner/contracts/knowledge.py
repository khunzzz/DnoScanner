from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from dnoscanner.domain.ids import DocumentId, KnowledgeSourceId


class QuerySpec(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    text: str
    namespace: str = "public"
    limit: int = Field(10, ge=1, le=50)


class KnowledgeHit(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    document_id: DocumentId
    source_id: KnowledgeSourceId
    title: str
    url: str
    snippet: str
    score: float = 0.0


class DocumentSlice(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    document_id: DocumentId
    text: str
    offset: int = Field(0, ge=0)
    length: int = Field(ge=0)
    truncated: bool = False


class Citation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    document_id: DocumentId
    external_id: str
    url: str
    content_hash: str
