from __future__ import annotations

import psycopg

from dnoscanner.contracts.knowledge import Citation, DocumentSlice, KnowledgeHit, QuerySpec
from dnoscanner.domain.ids import DocumentId, KnowledgeSourceId, WorkspaceId
from dnoscanner.domain.knowledge import KnowledgeDocument


class PostgresKnowledgeProvider:
    def __init__(self, dsn: str, workspace_id: WorkspaceId, source_id: KnowledgeSourceId) -> None:
        self._dsn = dsn
        self._workspace_id = workspace_id
        self._source_id = source_id

    async def health(self) -> bool:
        async with await psycopg.AsyncConnection.connect(self._dsn) as connection:
            cursor = await connection.execute("SELECT 1")
            return await cursor.fetchone() == (1,)

    async def index(self, document: KnowledgeDocument, redacted_text: str) -> None:
        async with await psycopg.AsyncConnection.connect(self._dsn) as connection:
            await connection.execute(
                """
                INSERT INTO knowledge_documents (
                    workspace_id, source_id, document_id, external_id, title, url,
                    content_hash, language, license, document_type, trust, namespace,
                    search_text, fetched_at, published_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (workspace_id, source_id, external_id) DO UPDATE SET
                    document_id = EXCLUDED.document_id, title = EXCLUDED.title, url = EXCLUDED.url,
                    content_hash = EXCLUDED.content_hash, search_text = EXCLUDED.search_text,
                    namespace = EXCLUDED.namespace, trust = EXCLUDED.trust, fetched_at = EXCLUDED.fetched_at
                """,
                (
                    document.workspace_id,
                    document.source_id,
                    document.id,
                    document.external_id,
                    document.title,
                    document.url,
                    document.content_hash.value,
                    document.language,
                    document.license,
                    document.document_type,
                    document.trust,
                    document.namespace,
                    redacted_text,
                    document.fetched_at,
                    document.published_at,
                ),
            )

    async def search(self, query: QuerySpec) -> tuple[KnowledgeHit, ...]:
        async with await psycopg.AsyncConnection.connect(self._dsn) as connection:
            cursor = await connection.execute(
                """
                SELECT document_id, title, url, substring(search_text from 1 for 500),
                       ts_rank(to_tsvector('simple', title || ' ' || search_text), plainto_tsquery('simple', %s))
                FROM knowledge_documents
                WHERE workspace_id = %s AND source_id = %s AND namespace = %s
                  AND to_tsvector('simple', title || ' ' || search_text) @@ plainto_tsquery('simple', %s)
                ORDER BY ts_rank(to_tsvector('simple', title || ' ' || search_text), plainto_tsquery('simple', %s)) DESC,
                         document_id
                LIMIT %s
                """,
                (query.text, self._workspace_id, self._source_id, query.namespace, query.text, query.text, query.limit),
            )
            rows = await cursor.fetchall()
        return tuple(
            KnowledgeHit(
                document_id=row[0],
                source_id=self._source_id,
                title=row[1],
                url=row[2],
                snippet=row[3],
                score=row[4],
            )
            for row in rows
        )

    async def fetch(self, document_id: DocumentId, offset: int = 0, length: int = 4000) -> DocumentSlice:
        async with await psycopg.AsyncConnection.connect(self._dsn) as connection:
            cursor = await connection.execute(
                "SELECT search_text FROM knowledge_documents WHERE workspace_id = %s AND source_id = %s AND document_id = %s",
                (self._workspace_id, self._source_id, document_id),
            )
            row = await cursor.fetchone()
        if row is None:
            raise KeyError(document_id)
        text = row[0]
        return DocumentSlice(
            document_id=document_id,
            text=text[offset : offset + length],
            offset=offset,
            length=min(length, len(text[offset:])),
            truncated=offset + length < len(text),
        )

    async def citations(self, document_id: DocumentId) -> Citation:
        async with await psycopg.AsyncConnection.connect(self._dsn) as connection:
            cursor = await connection.execute(
                "SELECT external_id, url, content_hash FROM knowledge_documents WHERE workspace_id = %s AND source_id = %s AND document_id = %s",
                (self._workspace_id, self._source_id, document_id),
            )
            row = await cursor.fetchone()
        if row is None:
            raise KeyError(document_id)
        return Citation(document_id=document_id, external_id=row[0], url=row[1], content_hash=row[2])
