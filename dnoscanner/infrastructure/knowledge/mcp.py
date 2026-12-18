from __future__ import annotations

from typing import Any
from uuid import uuid4

import httpx

from dnoscanner.contracts.knowledge import Citation, DocumentSlice, KnowledgeHit, QuerySpec
from dnoscanner.domain.ids import DocumentId
from dnoscanner.domain.knowledge import KnowledgeDocument


class MCPKnowledgeProvider:
    def __init__(
        self,
        endpoint: str,
        *,
        api_key: str | None = None,
        timeout: float = 30,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._client = httpx.AsyncClient(
            base_url=endpoint,
            headers={"Authorization": f"Bearer {api_key}"} if api_key else {},
            timeout=timeout,
            transport=transport,
        )

    async def health(self) -> bool:
        try:
            return await self._call("ping", {}) is not None
        except (httpx.HTTPError, ValueError):
            return False

    async def index(self, document: KnowledgeDocument, redacted_text: str) -> None:
        raise PermissionError("MCP knowledge source is read-only")

    async def search(self, query: QuerySpec) -> tuple[KnowledgeHit, ...]:
        result = await self._call(
            "tools/call", {"name": "knowledge.search", "arguments": query.model_dump(mode="json")}
        )
        return tuple(KnowledgeHit.model_validate(item) for item in self._content(result))

    async def fetch(self, document_id: DocumentId, offset: int = 0, length: int = 4000) -> DocumentSlice:
        result = await self._call(
            "tools/call",
            {
                "name": "knowledge.fetch",
                "arguments": {"document_id": str(document_id), "offset": offset, "length": length},
            },
        )
        return DocumentSlice.model_validate(self._content(result))

    async def citations(self, document_id: DocumentId) -> Citation:
        result = await self._call(
            "tools/call",
            {"name": "knowledge.citations", "arguments": {"document_id": str(document_id)}},
        )
        return Citation.model_validate(self._content(result))

    async def _call(self, method: str, params: dict[str, Any]) -> Any:
        response = await self._client.post(
            "/",
            json={"jsonrpc": "2.0", "id": uuid4().hex, "method": method, "params": params},
        )
        response.raise_for_status()
        value = response.json()
        if "error" in value:
            raise ValueError("MCP knowledge provider returned an error")
        return value.get("result")

    @staticmethod
    def _content(result: Any) -> Any:
        if isinstance(result, dict) and "structuredContent" in result:
            return result["structuredContent"]
        if isinstance(result, dict) and "content" in result:
            return result["content"]
        return result
