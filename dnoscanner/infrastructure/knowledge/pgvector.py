from __future__ import annotations

import re
from typing import Any

import psycopg
from psycopg import sql

from dnoscanner.contracts.knowledge import Citation, DocumentSlice, KnowledgeHit, QuerySpec
from dnoscanner.domain.ids import DocumentId, KnowledgeSourceId, WorkspaceId
from dnoscanner.domain.knowledge import KnowledgeDocument
from dnoscanner.ports.knowledge import EmbeddingProvider


class PgvectorKnowledgeProvider:
    def __init__(
        self,
        dsn: str,
        workspace_id: WorkspaceId,
        source_id: KnowledgeSourceId,
        config: dict[str, Any],
        embedding: EmbeddingProvider | None = None,
    ) -> None:
        self._dsn = dsn
        self._workspace_id = workspace_id
        self._source_id = source_id
        self._embedding = embedding
        self._schema = self._identifier(config.get("schema", "public"))
        self._table = self._identifier(config["table"])
        self._columns = {
            name: self._identifier(config.get(name, default))
            for name, default in {
                "id": "id",
                "external_id": "external_id",
                "title": "title",
                "url": "url",
                "content": "content",
                "content_hash": "content_hash",
                "namespace": "namespace",
            }.items()
        }
        self._embedding_column = self._identifier(config.get("embedding_column", "embedding"))

    async def health(self) -> bool:
        async with await psycopg.AsyncConnection.connect(self._dsn) as connection:
            cursor = await connection.execute("SELECT 1")
            return await cursor.fetchone() == (1,)

    async def index(self, document: KnowledgeDocument, redacted_text: str) -> None:
        raise PermissionError("External pgvector source is read-only")

    async def search(self, query: QuerySpec) -> tuple[KnowledgeHit, ...]:
        columns = self._columns
        base = sql.SQL("SELECT {id}, {title}, {url}, substring({content} from 1 for 500)").format(
            id=columns["id"], title=columns["title"], url=columns["url"], content=columns["content"]
        )
        where = sql.SQL("WHERE {namespace} = %s").format(namespace=columns["namespace"])
        parameters: list[object] = [query.namespace]
        if self._embedding is not None:
            vector = "[" + ",".join(str(value) for value in await self._embedding.embed(query.text)) + "]"
            score = sql.SQL("1 / (1 + ({embedding} <=> %s::vector))").format(embedding=self._embedding_column)
            parameters.append(vector)
            order = sql.SQL("ORDER BY {embedding} <=> %s::vector, {id}").format(
                embedding=self._embedding_column, id=columns["id"]
            )
            parameters.append(vector)
        else:
            score = sql.SQL(
                "ts_rank(to_tsvector('simple', {title} || ' ' || {content}), plainto_tsquery('simple', %s))"
            ).format(title=columns["title"], content=columns["content"])
            parameters.append(query.text)
            where += sql.SQL(
                " AND to_tsvector('simple', {title} || ' ' || {content}) @@ plainto_tsquery('simple', %s)"
            ).format(title=columns["title"], content=columns["content"])
            parameters.append(query.text)
            order = sql.SQL("ORDER BY 5 DESC, {id}").format(id=columns["id"])
        statement = sql.SQL("{base}, {score} FROM {schema}.{table} {where} {order} LIMIT %s").format(
            base=base,
            score=score,
            schema=sql.Identifier(self._schema),
            table=sql.Identifier(self._table),
            where=where,
            order=order,
        )
        parameters.append(query.limit)
        async with await psycopg.AsyncConnection.connect(self._dsn) as connection:
            cursor = await connection.execute(statement, parameters)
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
        statement = sql.SQL("SELECT {content} FROM {schema}.{table} WHERE {id} = %s").format(
            content=self._columns["content"],
            schema=sql.Identifier(self._schema),
            table=sql.Identifier(self._table),
            id=self._columns["id"],
        )
        async with await psycopg.AsyncConnection.connect(self._dsn) as connection:
            cursor = await connection.execute(statement, (document_id,))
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
        statement = sql.SQL("SELECT {external}, {url}, {hash} FROM {schema}.{table} WHERE {id} = %s").format(
            external=self._columns["external_id"],
            url=self._columns["url"],
            hash=self._columns["content_hash"],
            schema=sql.Identifier(self._schema),
            table=sql.Identifier(self._table),
            id=self._columns["id"],
        )
        async with await psycopg.AsyncConnection.connect(self._dsn) as connection:
            cursor = await connection.execute(statement, (document_id,))
            row = await cursor.fetchone()
        if row is None:
            raise KeyError(document_id)
        return Citation(document_id=document_id, external_id=row[0], url=row[1], content_hash=row[2])

    @staticmethod
    def _identifier(value: str) -> str:
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", value):
            raise ValueError(f"Invalid SQL identifier: {value}")
        return value
