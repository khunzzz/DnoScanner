from __future__ import annotations

import json
from collections.abc import Callable
from typing import TypedDict
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict

from dnoscanner.application.errors import AggregateNotFound
from dnoscanner.application.unit_of_work import UnitOfWork
from dnoscanner.contracts.events import EventEnvelope
from dnoscanner.domain.common import Fingerprint, canonical_json, deterministic_id
from dnoscanner.domain.ids import EngagementId, TargetProfileId, WorkspaceId
from dnoscanner.domain.target import TargetProfile
from dnoscanner.ports.clock import Clock


class _ProfileValues(TypedDict):
    origins: tuple[str, ...]
    protocols: tuple[str, ...]
    roles: tuple[str, ...]
    risk_areas: tuple[str, ...]
    capabilities: tuple[str, ...]
    endpoint_count: int
    observation_count: int
    state_hash: Fingerprint


class TargetProfileResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    profile: TargetProfile
    changed: bool = False


class TargetProfileService:
    def __init__(
        self,
        uow_factory: Callable[[], UnitOfWork],
        clock: Clock,
        action_kinds: tuple[str, ...] = (),
    ) -> None:
        self._uow_factory = uow_factory
        self._clock = clock
        self._action_kinds = action_kinds

    async def refresh(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        *,
        actor: str = "system",
        correlation_id: UUID | None = None,
    ) -> TargetProfileResult:
        correlation_id = correlation_id or uuid4()
        now = self._clock.now()
        async with self._uow_factory() as uow:
            engagement = await uow.engagements.get(workspace_id, engagement_id)
            if engagement is None:
                raise AggregateNotFound("engagement", engagement_id)
            templates = await uow.request_templates.list(workspace_id, engagement_id)
            observations = await uow.observations.list(workspace_id, engagement_id)
            coverage = await uow.coverage.list(workspace_id, engagement_id)
            traffic = await uow.traffic.list(workspace_id, engagement_id)
            graphs = await uow.graphs.list(workspace_id, engagement_id)
            locks = await uow.tool_locks.list(workspace_id, workspace_id)
            lock = max(locks, key=lambda item: item.version) if locks else None
            origins = {origin.key for origin in engagement.scope.origins}
            origins.update(item.origin.key for item in templates)
            for graph in graphs:
                for node in graph.nodes:
                    attributes = dict(node.attributes)
                    if node.kind == "asset" and "origin" in attributes:
                        origins.add(json.loads(attributes["origin"]))
            roles = {item.source_role for item in templates}
            roles.update(item.role for item in traffic)
            risks = {
                item.cell.risk_area
                for item in coverage
                if hasattr(item.cell, "risk_area") and item.cell.risk_area != "unassessed"
            }
            tools = tuple(f"tool.{item.name}" for item in lock.tools) if lock is not None else ()
            capabilities = tuple(sorted(set((*self._action_kinds, *tools))))
            protocols = sorted(_protocols(capabilities))
            state_hash = Fingerprint.create(
                "dnoscanner.target-profile.state.v1",
                canonical_json(
                    {
                        "origins": sorted(origins),
                        "roles": sorted(roles),
                        "risks": sorted(risks),
                        "capabilities": capabilities,
                        "endpoint_count": len(templates),
                        "observation_count": len(observations),
                        "tool_lock": str(lock.id) if lock is not None else None,
                    }
                ),
            )
            profile_id = TargetProfileId(deterministic_id("dnoscanner.target-profile.v1", str(engagement_id)))
            existing = await uow.target_profiles.get(workspace_id, profile_id)
            values: _ProfileValues = {
                "origins": tuple(sorted(origins)),
                "protocols": tuple(protocols),
                "roles": tuple(sorted(roles)),
                "risk_areas": tuple(sorted(risks)),
                "capabilities": capabilities,
                "endpoint_count": len(templates),
                "observation_count": len(observations),
                "state_hash": state_hash,
            }
            if existing is None:
                profile = TargetProfile.create(engagement_id, created_at=now, **values)
            else:
                profile = existing.refresh(now=now, **values)
            changed = existing is None or profile != existing
            if changed:
                if existing is None:
                    await uow.target_profiles.add(workspace_id, profile)
                else:
                    await uow.target_profiles.save(workspace_id, profile, existing.version)
                await uow.events.append(
                    workspace_id,
                    EventEnvelope.create(
                        event_type="target_profile.updated",
                        schema_version=1,
                        occurred_at=now,
                        workspace_id=workspace_id,
                        engagement_id=engagement_id,
                        aggregate_type="target_profile",
                        aggregate_id=profile.id,
                        aggregate_version=profile.version,
                        actor=actor,
                        correlation_id=correlation_id,
                        payload={
                            "state_hash": profile.state_hash.value,
                            "endpoints": profile.endpoint_count,
                            "observations": profile.observation_count,
                            "capabilities": list(profile.capabilities),
                        },
                    ),
                )
            await uow.commit()
        return TargetProfileResult(profile=profile, changed=changed)

    async def current(self, workspace_id: WorkspaceId, engagement_id: EngagementId) -> TargetProfile | None:
        profile_id = TargetProfileId(deterministic_id("dnoscanner.target-profile.v1", str(engagement_id)))
        async with self._uow_factory() as uow:
            profile = await uow.target_profiles.get(workspace_id, profile_id)
            await uow.commit()
        return profile


def _protocols(capabilities: tuple[str, ...]) -> set[str]:
    protocols = set()
    for capability in capabilities:
        if capability == "http.request":
            protocols.add("http1")
        elif capability.startswith("protocol."):
            protocols.add(capability.removeprefix("protocol."))
        elif capability == "browser.capture":
            protocols.add("browser")
        elif capability.startswith("tool."):
            protocols.add("sandbox")
    return protocols
