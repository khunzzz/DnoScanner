from __future__ import annotations

import json
from collections.abc import Callable
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from uuid import UUID

from dnoscanner.application.evidence import EvidenceService
from dnoscanner.application.observations import ObservationService
from dnoscanner.application.sessions import SessionBroker
from dnoscanner.application.traffic import TrafficService
from dnoscanner.application.unit_of_work import UnitOfWork
from dnoscanner.contracts.traffic import (
    ConnectionKind,
    ConnectionProvenance,
    EndpointEvidence,
    ReplayMode,
    RequestTemplate,
    TrafficExchange,
    ValueSpec,
)
from dnoscanner.domain.budget import Usage
from dnoscanner.domain.common import Fingerprint, canonical_json, deterministic_id
from dnoscanner.domain.coverage import CoverageRecord, CoverageState, WebCoverageCell
from dnoscanner.domain.engagement import Origin
from dnoscanner.domain.errors import InvariantViolation
from dnoscanner.domain.evidence import EvidenceRole
from dnoscanner.domain.execution import Action, Observation
from dnoscanner.domain.ids import (
    ArtifactId,
    AssetId,
    CoverageId,
    EvidenceId,
    ObservationId,
    RequestTemplateId,
    TrafficExchangeId,
)
from dnoscanner.domain.noise import NoiseProfile
from dnoscanner.domain.session import Session, SessionCredential, SessionStatus
from dnoscanner.infrastructure.execution.scoped import ScopeResolver
from dnoscanner.ports.artifacts import ArtifactStore
from dnoscanner.ports.clock import Clock
from dnoscanner.ports.execution import ExecutionContext, ExecutorOutcome, ExecutorResult, ResolvedEndpoint
from dnoscanner.ports.http import HttpConnectionMetadata, HttpRequestData, HttpResponseData, HttpTransport
from dnoscanner.ports.rate_limits import RequestGate
from dnoscanner.ports.secrets import SecretVault


class ReplayExecutionError(RuntimeError):
    pass


class HttpReplayExecutor:
    def __init__(
        self,
        uow_factory: Callable[[], UnitOfWork],
        vault: SecretVault,
        sessions: SessionBroker,
        gate: RequestGate,
        transport: HttpTransport,
        artifacts: ArtifactStore,
        evidence: EvidenceService,
        observations: ObservationService,
        traffic: TrafficService,
        clock: Clock,
        *,
        resolver: ScopeResolver | None = None,
        profiles: tuple[NoiseProfile, ...] = (),
        proxy_chain: tuple[str, ...] = (),
    ) -> None:
        self._uow_factory = uow_factory
        self._vault = vault
        self._sessions = sessions
        self._gate = gate
        self._transport = transport
        self._artifacts = artifacts
        self._evidence = evidence
        self._observations = observations
        self._traffic = traffic
        self._clock = clock
        self._resolver = resolver or ScopeResolver()
        self._proxy_chain = proxy_chain
        defaults = tuple(NoiseProfile.preset(name) for name in ("passive", "low", "normal", "aggressive"))
        self._profiles = {profile.name: profile for profile in (*defaults, *profiles)}

    async def execute(
        self,
        action: Action,
        attempt: int,
        context: ExecutionContext | None = None,
    ) -> ExecutorResult:
        if context is None:
            raise ValueError("HTTP replay requires execution context")
        if action.spec.kind != "http.request":
            return ExecutorResult(outcome=ExecutorOutcome.FAILED, reason="Unsupported action kind")
        observation_id = ObservationId(deterministic_id("dnoscanner.replay.observation.v1", (str(action.id), attempt)))
        existing = await self._existing_result(context, action, observation_id)
        if existing is not None:
            return existing
        sent = False
        try:
            template = await self._template(context, action)
            role = self._parameter(action, "role")
            replay_mode = ReplayMode(self._parameter(action, "replay_mode"))
            profile_name = self._parameter(action, "noise_profile")
            try:
                profile = self._profiles[profile_name]
            except KeyError as exc:
                raise ReplayExecutionError("Noise profile is unavailable") from exc
            limit = profile.for_origin(template.origin)
            session = await self._prepare_session(context, action, template, role)
            all_evidence: list[EvidenceId] = []
            calls = 0
            resolved: ResolvedEndpoint | None = None
            while True:
                request = await self._prepared_request(template, role, session, action)
                endpoint = await self._resolver.resolve(context.scope, template.origin, self._clock.now())
                resolved = endpoint
                async with self._gate.acquire(
                    context.workspace_id,
                    action.engagement_id,
                    action.id,
                    template.origin,
                    limit,
                ):
                    sent = True
                    response = await self._transport.send(
                        request,
                        endpoint,
                        timeout_seconds=limit.timeout_seconds,
                        max_response_bytes=limit.max_response_bytes,
                    )
                calls += 1
                evidence_ids = await self._capture_exchange(
                    context,
                    action,
                    template,
                    request,
                    response,
                    replay_mode,
                    role,
                    session,
                    calls,
                )
                all_evidence.extend(evidence_ids)
                await self._record_traffic(
                    context,
                    action,
                    template,
                    response,
                    resolved,
                    replay_mode,
                    role,
                    session,
                    evidence_ids,
                    calls,
                )
                await self._gate.backoff(action.engagement_id, template.origin, response.status_code, limit)
                if session is not None:
                    session = await self._sessions.after_response(
                        context.workspace_id,
                        session.id,
                        response,
                        actor="executor",
                        correlation_id=context.correlation_id,
                    )
                    if (
                        session.status == SessionStatus.INVALID
                        and session.can_refresh
                        and not action.spec.side_effecting
                        and calls == 1
                    ):
                        session = await self._sessions.refresh(
                            context.workspace_id,
                            session.id,
                            expected_version=None,
                            actor="executor",
                            correlation_id=context.correlation_id,
                        )
                        continue
                break
            return await self._record_result(
                context,
                action,
                template,
                replay_mode,
                response,
                observation_id,
                all_evidence,
                calls,
                resolved,
                role,
            )
        except Exception as exc:
            outcome = ExecutorOutcome.UNKNOWN if sent and action.spec.side_effecting else ExecutorOutcome.FAILED
            return ExecutorResult(
                outcome=outcome,
                reason=f"HTTP replay failed: {type(exc).__name__}",
                actual=Usage(actions=1, side_effects=int(action.spec.side_effecting)),
            )

    async def _prepare_session(
        self,
        context: ExecutionContext,
        action: Action,
        template: RequestTemplate,
        role: str,
    ) -> Session | None:
        if role == "anonymous":
            return None
        return await self._sessions.prepare(
            context.workspace_id,
            action.engagement_id,
            template.origin,
            role,
            actor="executor",
            correlation_id=context.correlation_id,
        )

    async def _prepared_request(
        self,
        template: RequestTemplate,
        role: str,
        session: Session | None,
        action: Action,
    ) -> HttpRequestData:
        request = await self._request(template, role, session)
        if session is not None:
            request = await self._sessions.before_request(session, request)
        request = self._finalize_request(request)
        if self._proxy_chain:
            request = self._with_correlation(request, action)
        return request

    async def _record_result(
        self,
        context: ExecutionContext,
        action: Action,
        template: RequestTemplate,
        replay_mode: ReplayMode,
        response: HttpResponseData,
        observation_id: ObservationId,
        evidence_ids: list[EvidenceId],
        calls: int,
        resolved: ResolvedEndpoint | None,
        role: str,
    ) -> ExecutorResult:
        observation = Observation(
            id=observation_id,
            engagement_id=action.engagement_id,
            action_id=action.id,
            source="http.replay",
            observed_at=self._clock.now(),
            evidence_ids=tuple(evidence_ids),
            summary=f"Fresh {replay_mode.value} {template.method} {template.path} returned {response.status_code}",
        )
        asset_id = AssetId(deterministic_id("dnoscanner.asset.v1", (str(action.engagement_id), template.origin.key)))
        coverage_id = await self._coverage(context, template, role, asset_id)
        await self._observations.record(
            context.workspace_id,
            observation,
            anchor_asset_id=asset_id,
            coverage_id=coverage_id,
            actor="executor",
            correlation_id=context.correlation_id,
        )
        return ExecutorResult(
            outcome=ExecutorOutcome.SUCCEEDED,
            actual=Usage(actions=1, side_effects=int(action.spec.side_effecting), requests=calls),
            receipt=Fingerprint.create("dnoscanner.replay.receipt.v1", str(observation_id)).value,
            observation_id=observation_id,
            resolved_addresses=(resolved,) if resolved is not None else (),
        )

    async def _request(self, template: RequestTemplate, role: str, session: Session | None) -> HttpRequestData:
        headers: list[tuple[str, str]] = []
        for header in template.headers:
            value = await self._value(template, header.value, header.name, role, session, required=False)
            if value is not None:
                headers.append((header.name, value.decode("utf-8")))
        query: list[tuple[str, str]] = []
        for parameter in template.query:
            value = await self._value(template, parameter.value, parameter.name, role, session, required=False)
            if value is not None:
                query.append((parameter.name, value.decode("utf-8")))
        body = await self._body(template, role, session)
        if session is not None:
            credential_headers = [item for item in session.credentials if item.kind == "header"]
            for credential in credential_headers:
                value = await self._vault.material(credential.secret_ref, capability="http.replay")
                headers = [item for item in headers if item[0].lower() != credential.name.lower()]
                headers.append((credential.name, value.decode("utf-8")))
            cookies = [
                item for item in session.credentials if item.kind == "cookie" and self._cookie_matches(item, template)
            ]
            if cookies:
                headers = [item for item in headers if item[0].lower() != "cookie"]
                values = []
                for credential in cookies:
                    value = await self._vault.material(credential.secret_ref, capability="http.replay")
                    values.append(f"{credential.name}={value.decode('utf-8')}")
                headers.append(("Cookie", "; ".join(values)))
        return HttpRequestData(
            method=template.method,
            url=urlunsplit(
                (template.origin.scheme, self._netloc(template.origin), template.path, urlencode(query), "")
            ),
            headers=tuple(headers),
            body=body,
        )

    async def _value(
        self,
        template: RequestTemplate,
        value: ValueSpec,
        name: str,
        role: str,
        session: Session | None,
        *,
        required: bool,
    ) -> bytes | None:
        if value.value is not None:
            return value.value.encode("utf-8")
        if value.secret_ref is None:
            raise ReplayExecutionError("Secret value requires a reference")
        credential = self._credential(session, name)
        current_reference = None
        if session is not None:
            current_reference = next((ref for ref in session.all_secret_refs if ref.id == value.secret_ref.id), None)
        reference = credential.secret_ref if credential is not None else current_reference or value.secret_ref
        if role != template.source_role and credential is None:
            if required:
                raise ReplayExecutionError(f"No credential for target role: {name}")
            return None
        return await self._vault.material(reference, capability="http.replay")

    async def _body(self, template: RequestTemplate, role: str, session: Session | None) -> bytes:
        if template.body is None:
            return b""
        payload = await self._artifacts.get(template.body.artifact)
        if not template.body.replacements:
            return payload
        if template.body.media_type == "application/json":
            value = json.loads(payload)
            for replacement in template.body.replacements:
                secret = await self._value(
                    template,
                    ValueSpec(secret_ref=replacement.secret_ref),
                    replacement.pointer.rsplit("/", 1)[-1],
                    role,
                    session,
                    required=True,
                )
                if secret is None:
                    raise ReplayExecutionError("Required secret material is unavailable")
                self._replace_json(value, replacement.pointer, secret.decode("utf-8"))
            return canonical_json(value).encode("utf-8")
        if template.body.media_type == "application/x-www-form-urlencoded":
            parameters = []
            replacements = {item.pointer: item for item in template.body.replacements}
            for name, item in parse_qsl(payload.decode("utf-8"), keep_blank_values=True):
                form_replacement = replacements.get(name)
                if form_replacement is not None:
                    secret = await self._value(
                        template,
                        ValueSpec(secret_ref=form_replacement.secret_ref),
                        name,
                        role,
                        session,
                        required=True,
                    )
                    if secret is None:
                        raise ReplayExecutionError("Required secret material is unavailable")
                    item = secret.decode("utf-8")
                parameters.append((name, item))
            return urlencode(parameters).encode("utf-8")
        replacement = template.body.replacements[0]
        secret = await self._value(
            template,
            ValueSpec(secret_ref=replacement.secret_ref),
            "$",
            role,
            session,
            required=True,
        )
        if secret is None:
            raise ReplayExecutionError("Required secret material is unavailable")
        return secret

    async def _capture_exchange(
        self,
        context: ExecutionContext,
        action: Action,
        template: RequestTemplate,
        request: HttpRequestData,
        response: HttpResponseData,
        mode: ReplayMode,
        role: str,
        session: Session | None,
        call: int,
    ) -> tuple[EvidenceId, EvidenceId]:
        request_bytes = self._request_bytes(request)
        response_bytes = self._response_bytes(response)
        evidence_role = {
            ReplayMode.BASELINE: EvidenceRole.BASELINE,
            ReplayMode.PROOF: EvidenceRole.PROOF,
            ReplayMode.VERIFICATION: EvidenceRole.VERIFICATION,
            ReplayMode.NEGATIVE_CONTROL: EvidenceRole.NEGATIVE_CONTROL,
        }[mode]
        session_version = str(session.version) if session is not None else "anonymous"
        asset_id = AssetId(deterministic_id("dnoscanner.asset.v1", (str(action.engagement_id), template.origin.key)))
        ids = []
        for kind, payload, media_type in (
            ("request", request_bytes, "application/http-request"),
            ("response", response_bytes, "application/http-response"),
        ):
            evidence_id = EvidenceId(deterministic_id("dnoscanner.replay.evidence.v1", (str(action.id), call, kind)))
            evidence = await self._evidence.capture(
                context.workspace_id,
                action.engagement_id,
                payload,
                media_type,
                role,
                evidence_role,
                "http.replay",
                source_action_id=action.id,
                asset_ids=(asset_id,),
                scope_version=context.scope.version,
                target_build=self._target_build(response),
                session_version=session_version,
                acl=("sensitive", role),
                evidence_id=evidence_id,
                artifact_id=ArtifactId(deterministic_id("dnoscanner.replay.artifact.v1", (str(action.id), call, kind))),
                actor="executor",
                correlation_id=context.correlation_id,
            )
            ids.append(evidence.id)
        return ids[0], ids[1]

    async def _record_traffic(
        self,
        context: ExecutionContext,
        action: Action,
        template: RequestTemplate,
        response: HttpResponseData,
        resolved: ResolvedEndpoint,
        mode: ReplayMode,
        role: str,
        session: Session | None,
        evidence_ids: tuple[EvidenceId, EvidenceId],
        call: int,
    ) -> None:
        redirect_origin = None
        redirect_in_scope = None
        location = next((value for name, value in response.headers if name.lower() == "location"), None)
        if location:
            redirect_url = urljoin(template.origin.key + template.path, location)
            parsed = urlsplit(redirect_url)
            if parsed.scheme in {"http", "https"} and parsed.hostname:
                redirect_origin = Origin(
                    parsed.scheme,
                    parsed.hostname.lower(),
                    parsed.port or (443 if parsed.scheme == "https" else 80),
                )
                redirect_in_scope = context.scope.allows_origin(redirect_origin, self._clock.now())
        connection_metadata = response.connection or HttpConnectionMetadata(
            connected=EndpointEvidence(host=resolved.ip, port=resolved.port, family=resolved.family),
            kind=ConnectionKind.DIRECT,
        )
        exchange = TrafficExchange(
            id=TrafficExchangeId(deterministic_id("dnoscanner.traffic.v1", (str(action.id), call))),
            engagement_id=action.engagement_id,
            action_id=action.id,
            request_template_id=template.id,
            origin=template.origin,
            method=template.method,
            path=template.path,
            query_hash=Fingerprint.create(
                "dnoscanner.replay.query.v1",
                [
                    {
                        "name": item.name,
                        "value": item.value.value,
                        "secret": item.value.secret_ref.key if item.value.secret_ref else None,
                    }
                    for item in template.query
                ],
            )
            if template.query
            else None,
            role=role,
            session_id=session.id if session is not None else None,
            session_version=str(session.version) if session is not None else "anonymous",
            scope_version=context.scope.version,
            replay_mode=mode,
            status_code=response.status_code,
            duration_ms=response.duration_ms,
            evidence_ids=evidence_ids,
            redirect_origin=redirect_origin,
            redirect_in_scope=redirect_in_scope,
            recorded_at=self._clock.now(),
            proxy_chain=self._proxy_chain,
            connection=ConnectionProvenance(
                resolved=EndpointEvidence(host=resolved.ip, port=resolved.port, family=resolved.family),
                connected=connection_metadata.connected,
                kind=connection_metadata.kind,
                transformations=connection_metadata.transformations or self._proxy_chain,
            ),
        )
        await self._traffic.record(
            context.workspace_id,
            exchange,
            actor="executor",
            correlation_id=context.correlation_id,
        )

    async def _coverage(
        self,
        context: ExecutionContext,
        template: RequestTemplate,
        role: str,
        asset_id: AssetId,
    ) -> CoverageId:
        cell = WebCoverageCell(asset_id, template.path, template.method, role, "unassessed")
        async with self._uow_factory() as uow:
            records = await uow.coverage.list(context.workspace_id, template.engagement_id)
            coverage = next((item for item in records if item.cell == cell), None)
            if coverage is None:
                coverage = CoverageRecord(
                    CoverageId(
                        deterministic_id(
                            "dnoscanner.coverage.v1", (str(template.engagement_id), str(template.id), role)
                        )
                    ),
                    template.engagement_id,
                    cell,
                    CoverageState.UNEXPLORED,
                )
                await uow.coverage.add(context.workspace_id, coverage)
                await uow.commit()
            else:
                await uow.commit()
        return coverage.id

    async def _template(self, context: ExecutionContext, action: Action) -> RequestTemplate:
        template_id = RequestTemplateId(UUID(self._parameter(action, "template_id")))
        async with self._uow_factory() as uow:
            template = await uow.request_templates.get(context.workspace_id, template_id)
            await uow.commit()
        if template is None or template.engagement_id != action.engagement_id:
            raise ReplayExecutionError("Request template is unavailable in this engagement")
        return template

    async def _existing_result(
        self,
        context: ExecutionContext,
        action: Action,
        observation_id: ObservationId,
    ) -> ExecutorResult | None:
        async with self._uow_factory() as uow:
            observation = await uow.observations.get(context.workspace_id, observation_id)
            exchanges = await uow.traffic.list(context.workspace_id, action.engagement_id)
            await uow.commit()
        if observation is None:
            return None
        calls = len([item for item in exchanges if item.action_id == action.id])
        return ExecutorResult(
            outcome=ExecutorOutcome.SUCCEEDED,
            actual=Usage(actions=1, side_effects=int(action.spec.side_effecting), requests=calls),
            receipt=Fingerprint.create("dnoscanner.replay.receipt.v1", str(observation_id)).value,
            observation_id=observation_id,
        )

    @staticmethod
    def _credential(session: Session | None, name: str) -> SessionCredential | None:
        if session is None:
            return None
        normalized = name.lower()
        return next((item for item in session.credentials if item.name.lower() == normalized), None)

    @staticmethod
    def _cookie_matches(credential: SessionCredential, template: RequestTemplate) -> bool:
        domain = credential.domain.lstrip(".").lower()
        host = template.origin.host
        return (host == domain or host.endswith(f".{domain}")) and template.path.startswith(credential.path)

    @staticmethod
    def _replace_json(value: object, pointer: str, secret: str) -> None:
        parts = [part.replace("~1", "/").replace("~0", "~") for part in pointer.split("/")[1:]]
        current = value
        for part in parts[:-1]:
            if isinstance(current, list):
                current = current[int(part)]
            elif isinstance(current, dict):
                current = current[part]
            else:
                raise ReplayExecutionError("JSON replacement parent is invalid")
        if not parts:
            raise ReplayExecutionError("JSON root replacement is unsupported")
        if isinstance(current, list):
            current[int(parts[-1])] = secret
        elif isinstance(current, dict):
            current[parts[-1]] = secret
        else:
            raise ReplayExecutionError("JSON replacement parent is invalid")

    @staticmethod
    def _with_correlation(request: HttpRequestData, action: Action) -> HttpRequestData:
        reserved = {"x-dnoscanner-action-id", "x-dnoscanner-engagement-id"}
        headers = [(name, value) for name, value in request.headers if name.lower() not in reserved]
        headers.extend(
            (
                ("X-DnoScanner-Action-ID", str(action.id)),
                ("X-DnoScanner-Engagement-ID", str(action.engagement_id)),
            )
        )
        return request.model_copy(update={"headers": tuple(headers)})

    @staticmethod
    def _finalize_request(request: HttpRequestData) -> HttpRequestData:
        hop_by_hop = {
            "connection",
            "keep-alive",
            "proxy-authenticate",
            "proxy-authorization",
            "te",
            "trailer",
            "transfer-encoding",
            "upgrade",
            "host",
            "content-length",
        }
        headers = [(name, value) for name, value in request.headers if name.lower() not in hop_by_hop]
        parsed = urlsplit(request.url)
        host = parsed.hostname or ""
        if ":" in host:
            host = f"[{host}]"
        default_port = 443 if parsed.scheme == "https" else 80
        if parsed.port is not None and parsed.port != default_port:
            host = f"{host}:{parsed.port}"
        headers.append(("Host", host))
        if request.body or request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            headers.append(("Content-Length", str(len(request.body))))
        return request.model_copy(update={"headers": tuple(headers)})

    @staticmethod
    def _request_bytes(request: HttpRequestData) -> bytes:
        parsed = urlsplit(request.url)
        target = urlunsplit(("", "", parsed.path, parsed.query, ""))
        head = f"{request.method} {target} HTTP/1.1\r\n".encode()
        headers = b"".join(f"{name}: {value}\r\n".encode() for name, value in request.headers)
        return head + headers + b"\r\n" + request.body

    @staticmethod
    def _response_bytes(response: HttpResponseData) -> bytes:
        head = f"{response.http_version} {response.status_code} {response.reason}\r\n".encode()
        headers = b"".join(f"{name}: {value}\r\n".encode() for name, value in response.headers)
        return head + headers + b"\r\n" + response.body

    @staticmethod
    def _target_build(response: HttpResponseData) -> str:
        return next((value for name, value in response.headers if name.lower() == "x-target-build"), "unknown")

    @staticmethod
    def _netloc(origin: Origin) -> str:
        host = f"[{origin.host}]" if ":" in origin.host else origin.host
        default = 443 if origin.scheme == "https" else 80
        return host if origin.port == default else f"{host}:{origin.port}"

    @staticmethod
    def _parameter(action: Action, name: str) -> str:
        value = action.spec.parameters.get(name)
        if not isinstance(value, str) or not value:
            raise InvariantViolation(f"HTTP replay requires string parameter {name}")
        return value
