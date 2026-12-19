from __future__ import annotations

import base64
from urllib.parse import urlsplit, urlunsplit

from dnoscanner.contracts.protocols import ProtocolKind, ProtocolRequest, ProtocolResult
from dnoscanner.contracts.traffic import (
    ConnectionKind,
    ConnectionProvenance,
    EndpointEvidence,
    ReplayMode,
    RequestTemplate,
    TrafficExchange,
)
from dnoscanner.domain.budget import Usage
from dnoscanner.domain.common import Fingerprint, canonical_json, deterministic_id
from dnoscanner.domain.evidence import EvidenceRole
from dnoscanner.domain.execution import Action, Observation
from dnoscanner.domain.ids import ArtifactId, AssetId, EvidenceId, ObservationId, TrafficExchangeId
from dnoscanner.domain.session import Session
from dnoscanner.infrastructure.execution.scoped import ExecutionScopeError, ScopeResolver
from dnoscanner.infrastructure.http.executor import HttpReplayExecutor, ReplayExecutionError
from dnoscanner.ports.execution import ExecutionContext, ExecutorOutcome, ExecutorResult, ResolvedEndpoint
from dnoscanner.ports.http import HttpRequestData
from dnoscanner.ports.protocols import ProtocolAdapter


class ProtocolReplayExecutor:
    def __init__(
        self,
        replay: HttpReplayExecutor,
        adapters: tuple[ProtocolAdapter, ...],
        *,
        resolver: ScopeResolver | None = None,
    ) -> None:
        self._replay = replay
        self._resolver = resolver or replay._resolver
        self._adapters: dict[ProtocolKind, ProtocolAdapter] = {}
        for adapter in adapters:
            for protocol in adapter.descriptor().protocols:
                if protocol in self._adapters:
                    raise ValueError(f"Duplicate protocol adapter: {protocol.value}")
                self._adapters[protocol] = adapter

    async def execute(
        self,
        action: Action,
        attempt: int,
        context: ExecutionContext | None = None,
    ) -> ExecutorResult:
        if context is None:
            raise ValueError("Protocol replay requires execution context")
        try:
            protocol = self._protocol(action)
        except ValueError:
            return ExecutorResult(outcome=ExecutorOutcome.FAILED, reason="Unsupported protocol action kind")
        observation_id = ObservationId(
            deterministic_id("dnoscanner.protocol.observation.v1", (str(action.id), attempt))
        )
        existing = await self._replay._existing_result(context, action, observation_id)
        if existing is not None:
            return existing
        sent = False
        try:
            template = await self._replay._template(context, action)
            role = self._replay._parameter(action, "role")
            replay_mode = ReplayMode(self._replay._parameter(action, "replay_mode"))
            profile_name = self._replay._parameter(action, "noise_profile")
            try:
                profile = self._replay._profiles[profile_name]
            except KeyError as exc:
                raise ReplayExecutionError("Noise profile is unavailable") from exc
            limit = profile.for_origin(template.origin)
            if not context.scope.allows_origin(template.origin, self._replay._clock.now()):
                raise ExecutionScopeError("Protocol request origin is outside the engagement scope")
            session = await self._replay._prepare_session(context, action, template, role)
            prepared = await self._replay._prepared_request(template, role, session, action)
            endpoint = await self._resolver.resolve(context.scope, template.origin, self._replay._clock.now())
            request = self._protocol_request(protocol, prepared, limit.timeout_seconds, limit.max_response_bytes)
            adapter = self._adapters.get(protocol)
            if adapter is None:
                raise ReplayExecutionError("Protocol adapter is unavailable")
            async with self._replay._gate.acquire(
                context.workspace_id,
                action.engagement_id,
                action.id,
                template.origin,
                limit,
            ):
                sent = True
                result = await adapter.execute(request, endpoint)
            evidence_ids = await self._capture(context, action, template, prepared, result, replay_mode, role, session)
            await self._record_traffic(
                context,
                action,
                template,
                result,
                endpoint,
                replay_mode,
                role,
                session,
                evidence_ids,
            )
            observation = Observation(
                id=observation_id,
                engagement_id=action.engagement_id,
                action_id=action.id,
                source=f"protocol.{protocol.value}",
                observed_at=self._replay._clock.now(),
                evidence_ids=evidence_ids,
                summary=(
                    f"Fresh {replay_mode.value} {protocol.value} {template.path} returned "
                    f"{result.status_code} with {len(result.messages)} messages"
                ),
            )
            asset_id = AssetId(
                deterministic_id("dnoscanner.asset.v1", (str(action.engagement_id), template.origin.key))
            )
            coverage_id = await self._replay._coverage(context, template, role, asset_id)
            await self._replay._observations.record(
                context.workspace_id,
                observation,
                anchor_asset_id=asset_id,
                coverage_id=coverage_id,
                actor="executor",
                correlation_id=context.correlation_id,
            )
            return ExecutorResult(
                outcome=ExecutorOutcome.SUCCEEDED,
                actual=Usage(actions=1, side_effects=int(action.spec.side_effecting), requests=1),
                receipt=Fingerprint.create("dnoscanner.protocol.receipt.v1", str(observation_id)).value,
                observation_id=observation_id,
                resolved_addresses=(endpoint,),
            )
        except Exception as exc:
            outcome = ExecutorOutcome.UNKNOWN if sent and action.spec.side_effecting else ExecutorOutcome.FAILED
            return ExecutorResult(
                outcome=outcome,
                reason=f"Protocol replay failed: {type(exc).__name__}",
                actual=Usage(actions=1, side_effects=int(action.spec.side_effecting)),
            )

    @staticmethod
    def _protocol(action: Action) -> ProtocolKind:
        match action.spec.kind:
            case "protocol.http2":
                return ProtocolKind.HTTP2
            case "protocol.websocket":
                return ProtocolKind.WEBSOCKET
            case "protocol.sse":
                return ProtocolKind.SSE
            case _:
                raise ValueError("Unsupported protocol action")

    @staticmethod
    def _protocol_request(
        protocol: ProtocolKind,
        request: HttpRequestData,
        timeout_seconds: float,
        max_response_bytes: int,
    ) -> ProtocolRequest:
        parsed = urlsplit(request.url)
        scheme = parsed.scheme
        if protocol == ProtocolKind.WEBSOCKET:
            scheme = "wss" if scheme == "https" else "ws"
        headers = tuple((name, value) for name, value in request.headers if name.lower() != "host")
        return ProtocolRequest(
            protocol=protocol,
            method=request.method,
            url=urlunsplit((scheme, parsed.netloc, parsed.path, parsed.query, "")),
            headers=headers,
            body=request.body,
            timeout_seconds=timeout_seconds,
            max_response_bytes=max_response_bytes,
        )

    async def _capture(
        self,
        context: ExecutionContext,
        action: Action,
        template: RequestTemplate,
        request: HttpRequestData,
        result: ProtocolResult,
        mode: ReplayMode,
        role: str,
        session: Session | None,
    ) -> tuple[EvidenceId, EvidenceId]:
        evidence_role = {
            ReplayMode.BASELINE: EvidenceRole.BASELINE,
            ReplayMode.PROOF: EvidenceRole.PROOF,
            ReplayMode.VERIFICATION: EvidenceRole.VERIFICATION,
            ReplayMode.NEGATIVE_CONTROL: EvidenceRole.NEGATIVE_CONTROL,
        }[mode]
        asset_id = AssetId(deterministic_id("dnoscanner.asset.v1", (str(action.engagement_id), template.origin.key)))
        response_payload = canonical_json(
            {
                "protocol": result.protocol.value,
                "http_version": result.http_version,
                "status_code": result.status_code,
                "duration_ms": result.duration_ms,
                "truncated": result.truncated,
                "connection": result.connection.model_dump(mode="json") if result.connection else None,
                "messages": [
                    {
                        "sequence": message.sequence,
                        "direction": message.direction.value,
                        "event": message.event,
                        "message_id": message.message_id,
                        "data_base64": base64.b64encode(message.data).decode("ascii"),
                    }
                    for message in result.messages
                ],
            }
        ).encode()
        evidence_ids: list[EvidenceId] = []
        for kind, payload, media_type in (
            ("request", self._replay._request_bytes(request), "application/http-request"),
            ("response", response_payload, "application/vnd.dnoscanner.protocol+json"),
        ):
            evidence_id = EvidenceId(deterministic_id("dnoscanner.protocol.evidence.v1", (str(action.id), kind)))
            evidence = await self._replay._evidence.capture(
                context.workspace_id,
                action.engagement_id,
                payload,
                media_type,
                role,
                evidence_role,
                f"protocol.{result.protocol.value}",
                source_action_id=action.id,
                asset_ids=(asset_id,),
                scope_version=context.scope.version,
                target_build="unknown",
                session_version=str(session.version) if session is not None else "anonymous",
                acl=("sensitive", role),
                evidence_id=evidence_id,
                artifact_id=ArtifactId(deterministic_id("dnoscanner.protocol.artifact.v1", (str(action.id), kind))),
                actor="executor",
                correlation_id=context.correlation_id,
            )
            evidence_ids.append(evidence.id)
        return evidence_ids[0], evidence_ids[1]

    async def _record_traffic(
        self,
        context: ExecutionContext,
        action: Action,
        template: RequestTemplate,
        result: ProtocolResult,
        resolved: ResolvedEndpoint,
        mode: ReplayMode,
        role: str,
        session: Session | None,
        evidence_ids: tuple[EvidenceId, EvidenceId],
    ) -> None:
        connection = result.connection or ConnectionProvenance(
            resolved=EndpointEvidence(host=resolved.ip, port=resolved.port, family=resolved.family),
            connected=EndpointEvidence(host=resolved.ip, port=resolved.port, family=resolved.family),
            kind=ConnectionKind.DIRECT,
        )
        exchange = TrafficExchange(
            id=TrafficExchangeId(deterministic_id("dnoscanner.traffic.v1", (str(action.id), 1))),
            engagement_id=action.engagement_id,
            action_id=action.id,
            request_template_id=template.id,
            origin=template.origin,
            method=template.method,
            path=template.path,
            query_hash=None,
            role=role,
            session_id=session.id if session is not None else None,
            session_version=str(session.version) if session is not None else "anonymous",
            scope_version=context.scope.version,
            replay_mode=mode,
            status_code=result.status_code,
            duration_ms=result.duration_ms,
            evidence_ids=evidence_ids,
            recorded_at=self._replay._clock.now(),
            connection=connection,
        )
        await self._replay._traffic.record(
            context.workspace_id,
            exchange,
            actor="executor",
            correlation_id=context.correlation_id,
        )
