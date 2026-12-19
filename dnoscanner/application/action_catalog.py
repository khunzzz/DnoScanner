from __future__ import annotations

import json

from dnoscanner.contracts.context import ActionCapability, RequestTemplateReference
from dnoscanner.contracts.extensions import ExtensionManifest
from dnoscanner.contracts.traffic import ReplayMode, RequestTemplate
from dnoscanner.domain.tools import LockedTool, ToolLock


class ActionCatalog:
    def __init__(self, action_kinds: tuple[str, ...] = ()) -> None:
        self._action_kinds = action_kinds or (
            "http.request",
            "protocol.http2",
            "protocol.websocket",
            "protocol.sse",
        )

    def describe(
        self,
        templates: tuple[RequestTemplate, ...],
        lock: ToolLock | None = None,
    ) -> tuple[ActionCapability, ...]:
        result = []
        for kind in self._action_kinds:
            if kind == "browser.capture":
                result.append(
                    ActionCapability(
                        kind=kind,
                        description="Capture an in-scope page with the configured browser and the selected role.",
                        input_schema={
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["path", "role"],
                            "properties": {
                                "path": {"type": "string", "pattern": "^/"},
                                "role": {"type": "string", "minLength": 1},
                                "full_page": {"type": "boolean", "default": True},
                                "trace": {"type": "boolean", "default": False},
                                "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 120, "default": 30},
                                "max_requests": {"type": "integer", "minimum": 1, "maximum": 1000, "default": 50},
                                "evidence_role": {
                                    "type": "string",
                                    "enum": ["context", "baseline", "proof", "verification", "negative_control"],
                                    "default": "context",
                                },
                            },
                        },
                    )
                )
            elif kind == "http.request" or kind.startswith("protocol."):
                result.append(
                    ActionCapability(
                        kind=kind,
                        description="Replay one request template from the request_templates section with a selected role and evidence mode.",
                        input_schema={
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["template_id", "role", "replay_mode", "noise_profile"],
                            "properties": {
                                "template_id": {"type": "string", "format": "uuid"},
                                "role": {"type": "string", "minLength": 1},
                                "replay_mode": {"type": "string", "enum": [item.value for item in ReplayMode]},
                                "noise_profile": {
                                    "type": "string",
                                    "enum": ["passive", "low", "normal", "aggressive"],
                                },
                            },
                        },
                    )
                )
        if lock is not None:
            latest: dict[str, LockedTool] = {}
            for item in lock.tools:
                current = latest.get(item.name)
                if current is None or _version(item.tool_version) > _version(current.tool_version):
                    latest[item.name] = item
            for name, locked in sorted(latest.items()):
                manifest = ExtensionManifest.model_validate_json(locked.manifest_json)
                if manifest.execution is None:
                    continue
                result.append(
                    ActionCapability(
                        kind=f"tool.{name}",
                        description=(
                            f"Run workspace tool {name}@{locked.tool_version}. "
                            f"Capabilities: {', '.join(manifest.capabilities)}."
                        ),
                        input_schema={
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["input"],
                            "properties": {"input": json.loads(manifest.input_schema_json)},
                        },
                        binding={
                            "lock_id": str(lock.id),
                            "tool_name": name,
                            "tool_version": locked.tool_version,
                        },
                        side_effecting=manifest.execution.side_effecting,
                    )
                )
        return tuple(result)

    @staticmethod
    def templates(values: tuple[RequestTemplate, ...]) -> tuple[RequestTemplateReference, ...]:
        return tuple(
            RequestTemplateReference(
                id=str(item.id),
                origin=item.origin.key,
                method=item.method,
                path=item.path,
                source_role=item.source_role,
                side_effecting=item.side_effecting,
            )
            for item in sorted(values, key=lambda value: (value.origin.key, value.path, value.method, str(value.id)))
        )


def _version(value: str) -> tuple[int, ...]:
    return tuple(int(part) for part in value.split("."))
