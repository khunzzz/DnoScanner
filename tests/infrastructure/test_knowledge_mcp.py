from __future__ import annotations

import json
from uuid import uuid4

import httpx
import pytest

from dnoscanner.contracts.knowledge import QuerySpec
from dnoscanner.infrastructure.knowledge.mcp import MCPKnowledgeProvider


@pytest.mark.asyncio
async def test_mcp_knowledge_uses_json_rpc_and_typed_results() -> None:
    document_id = uuid4()
    source_id = uuid4()

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        assert payload["method"] == "tools/call"
        assert payload["params"]["name"] == "knowledge.search"
        assert request.headers["authorization"] == "Bearer private"
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": payload["id"],
                "result": {
                    "structuredContent": [
                        {
                            "document_id": str(document_id),
                            "source_id": str(source_id),
                            "title": "Report",
                            "url": "https://reports.example/1",
                            "snippet": "Bounded result",
                            "score": 1.0,
                        }
                    ]
                },
            },
        )

    provider = MCPKnowledgeProvider(
        "https://knowledge.example",
        api_key="private",
        transport=httpx.MockTransport(handler),
    )
    hits = await provider.search(QuerySpec(text="refund"))

    assert hits[0].document_id == document_id
    assert hits[0].snippet == "Bounded result"
