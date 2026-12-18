from __future__ import annotations

import json
from datetime import datetime
from enum import StrEnum
from typing import Any, cast

from pydantic.dataclasses import dataclass

from .common import Fingerprint, require_text, require_utc, utc_now
from .errors import InvariantViolation
from .ids import DocumentId, KnowledgeSourceId, WorkspaceId, new_id


class KnowledgeSourceKind(StrEnum):
    POSTGRES = "postgres"
    PGVECTOR = "pgvector"
    MCP = "mcp"


@dataclass(frozen=True, slots=True)
class KnowledgeSource:
    id: KnowledgeSourceId
    workspace_id: WorkspaceId
    name: str
    kind: KnowledgeSourceKind
    config_json: str
    enabled: bool
    created_at: datetime
    version: int = 1

    def __post_init__(self) -> None:
        require_text(self.name, "knowledge source name")
        require_utc(self.created_at, "knowledge source creation time")
        if self.version < 1:
            raise InvariantViolation("Knowledge source version must be positive")
        try:
            config = json.loads(self.config_json)
        except json.JSONDecodeError as exc:
            raise InvariantViolation("Knowledge source config must be JSON") from exc
        if not isinstance(config, dict):
            raise InvariantViolation("Knowledge source config must be an object")
        for key in config:
            if key.lower() in {"dsn", "api_key", "password", "token", "secret"}:
                raise InvariantViolation("Knowledge source config must contain secret references")

    @classmethod
    def create(
        cls,
        workspace_id: WorkspaceId,
        name: str,
        kind: KnowledgeSourceKind,
        config: dict[str, Any],
    ) -> KnowledgeSource:
        return cls(
            KnowledgeSourceId(new_id()),
            workspace_id,
            name,
            kind,
            json.dumps(config, sort_keys=True, separators=(",", ":")),
            True,
            utc_now(),
        )

    @property
    def config(self) -> dict[str, Any]:
        return cast(dict[str, Any], json.loads(self.config_json))


@dataclass(frozen=True, slots=True)
class KnowledgeDocument:
    id: DocumentId
    workspace_id: WorkspaceId
    source_id: KnowledgeSourceId
    external_id: str
    title: str
    url: str
    content_hash: Fingerprint
    language: str
    license: str
    document_type: str
    trust: str
    namespace: str
    fetched_at: datetime
    published_at: datetime | None = None

    def __post_init__(self) -> None:
        for value in (self.external_id, self.title, self.url, self.language, self.document_type, self.namespace):
            require_text(value, "knowledge document field")
        require_utc(self.fetched_at, "document fetch time")
        if self.published_at is not None:
            require_utc(self.published_at, "document publication time")
        if self.trust not in {"third_party_claim", "operator_input", "public"}:
            raise InvariantViolation("Unknown knowledge trust classification")

    @classmethod
    def create(
        cls,
        workspace_id: WorkspaceId,
        source_id: KnowledgeSourceId,
        external_id: str,
        title: str,
        url: str,
        content: bytes,
        *,
        language: str = "unknown",
        license: str = "unknown",
        document_type: str = "report",
        trust: str = "third_party_claim",
        namespace: str = "public",
        fetched_at: datetime | None = None,
        published_at: datetime | None = None,
    ) -> KnowledgeDocument:
        return cls(
            DocumentId(new_id()),
            workspace_id,
            source_id,
            external_id,
            title,
            url,
            Fingerprint.for_bytes(content),
            language,
            license,
            document_type,
            trust,
            namespace,
            fetched_at or utc_now(),
            published_at,
        )
