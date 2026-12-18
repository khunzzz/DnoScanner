from __future__ import annotations

import httpx

from dnoscanner.domain.knowledge import KnowledgeSource, KnowledgeSourceKind
from dnoscanner.domain.secrets import SecretRef
from dnoscanner.ports.knowledge import KnowledgeProvider
from dnoscanner.ports.secrets import SecretVault

from .mcp import MCPKnowledgeProvider
from .pgvector import PgvectorKnowledgeProvider
from .postgres import PostgresKnowledgeProvider


class HTTPEmbeddingProvider:
    def __init__(self, endpoint: str, model: str) -> None:
        self._endpoint = endpoint
        self._model = model

    async def embed(self, text: str) -> tuple[float, ...]:
        async with httpx.AsyncClient(timeout=60) as client:
            response = await client.post(self._endpoint, json={"text": text, "model": self._model})
            response.raise_for_status()
            return tuple(float(item) for item in response.json()["embedding"])


class KnowledgeProviderFactory:
    def __init__(self, vault: SecretVault) -> None:
        self._vault = vault

    async def create(self, source: KnowledgeSource) -> KnowledgeProvider:
        config = source.config
        if source.kind in {KnowledgeSourceKind.POSTGRES, KnowledgeSourceKind.PGVECTOR}:
            reference = SecretRef(**config["dsn_ref"])
            dsn = (await self._vault.material(reference, capability="knowledge.read")).decode("utf-8")
            if source.kind == KnowledgeSourceKind.POSTGRES:
                return PostgresKnowledgeProvider(dsn, source.workspace_id, source.id)
            embedding = None
            if config.get("embedding_endpoint"):
                embedding = HTTPEmbeddingProvider(config["embedding_endpoint"], config["embedding_model"])
            return PgvectorKnowledgeProvider(dsn, source.workspace_id, source.id, config, embedding)
        api_key = None
        if config.get("api_key_ref"):
            reference = SecretRef(**config["api_key_ref"])
            api_key = (await self._vault.material(reference, capability="knowledge.read")).decode("utf-8")
        return MCPKnowledgeProvider(config["endpoint"], api_key=api_key)
