from __future__ import annotations

from typing import Protocol

from dnoscanner.contracts.knowledge import Citation, DocumentSlice, KnowledgeHit, QuerySpec
from dnoscanner.domain.ids import DocumentId
from dnoscanner.domain.knowledge import KnowledgeDocument, KnowledgeSource


class KnowledgeProvider(Protocol):
    async def health(self) -> bool: ...

    async def index(self, document: KnowledgeDocument, redacted_text: str) -> None: ...

    async def search(self, query: QuerySpec) -> tuple[KnowledgeHit, ...]: ...

    async def fetch(self, document_id: DocumentId, offset: int = 0, length: int = 4000) -> DocumentSlice: ...

    async def citations(self, document_id: DocumentId) -> Citation: ...


class EmbeddingProvider(Protocol):
    async def embed(self, text: str) -> tuple[float, ...]: ...


class KnowledgeProviderFactory(Protocol):
    async def create(self, source: KnowledgeSource) -> KnowledgeProvider: ...
