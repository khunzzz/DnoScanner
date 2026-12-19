from __future__ import annotations

import json
from datetime import datetime

from pydantic.dataclasses import dataclass

from .common import Fingerprint, canonical_json, require_text, require_utc, utc_now
from .errors import InvariantViolation
from .ids import ToolLockId, WorkspaceId, new_id


@dataclass(frozen=True, slots=True)
class LockedTool:
    name: str
    tool_version: str
    manifest_json: str
    digest: Fingerprint

    def __post_init__(self) -> None:
        require_text(self.name, "tool name")
        require_text(self.tool_version, "tool version")
        try:
            manifest = json.loads(self.manifest_json)
        except json.JSONDecodeError as exc:
            raise InvariantViolation("Locked tool manifest must be valid JSON") from exc
        if not isinstance(manifest, dict) or canonical_json(manifest) != self.manifest_json:
            raise InvariantViolation("Locked tool manifest must be canonical JSON")
        if self.digest != Fingerprint.for_bytes(self.manifest_json.encode()):
            raise InvariantViolation("Locked tool digest does not match its manifest")


@dataclass(frozen=True, slots=True)
class ToolLock:
    id: ToolLockId
    workspace_id: WorkspaceId
    tools: tuple[LockedTool, ...]
    version: int
    created_at: datetime

    def __post_init__(self) -> None:
        if self.version < 1:
            raise InvariantViolation("Tool lock version must be positive")
        require_utc(self.created_at, "tool lock creation")
        keys = [(item.name, item.tool_version) for item in self.tools]
        if len(set(keys)) != len(keys):
            raise InvariantViolation("Tool lock contains duplicate name/version entries")

    @classmethod
    def create(
        cls,
        workspace_id: WorkspaceId,
        tools: tuple[LockedTool, ...],
        version: int,
        *,
        created_at: datetime | None = None,
    ) -> ToolLock:
        if not tools:
            raise InvariantViolation("Tool lock must contain at least one tool")
        return cls(ToolLockId(new_id()), workspace_id, tools, version, created_at or utc_now())

    def tool(self, name: str, version: str) -> LockedTool | None:
        return next((item for item in self.tools if (item.name, item.tool_version) == (name, version)), None)
