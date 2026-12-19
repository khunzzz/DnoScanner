from __future__ import annotations

from collections.abc import Callable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from dnoscanner.application.browser_surface import BrowserSurfaceService
from dnoscanner.application.evidence import EvidenceService
from dnoscanner.application.observations import ObservationService
from dnoscanner.application.sessions import SessionBroker
from dnoscanner.application.unit_of_work import UnitOfWork
from dnoscanner.contracts.browser import BrowserCapture, BrowserCaptureRequest
from dnoscanner.contracts.events import EventEnvelope
from dnoscanner.domain.budget import Usage
from dnoscanner.domain.common import Fingerprint, canonical_json, deterministic_id
from dnoscanner.domain.coverage import CoverageRecord, CoverageState, WebCoverageCell
from dnoscanner.domain.engagement import Origin
from dnoscanner.domain.evidence import Evidence, EvidenceRole
from dnoscanner.domain.execution import Action, Observation
from dnoscanner.domain.ids import ArtifactId, AssetId, CoverageId, EvidenceId, ObservationId
from dnoscanner.domain.session import Session
from dnoscanner.ports.browser import BrowserEngine
from dnoscanner.ports.clock import Clock
from dnoscanner.ports.execution import ExecutionContext, ExecutorOutcome, ExecutorResult
from dnoscanner.ports.secrets import SecretVault


class PlaywrightBrowserExecutor:
    def __init__(
        self,
        uow_factory: Callable[[], UnitOfWork],
        engine: BrowserEngine,
        vault: SecretVault,
        sessions: SessionBroker,
        evidence: EvidenceService,
        observations: ObservationService,
        clock: Clock,
    ) -> None:
        self._uow_factory = uow_factory
        self._engine = engine
        self._vault = vault
        self._sessions = sessions
        self._evidence = evidence
        self._observations = observations
        self._clock = clock
        self._surface = BrowserSurfaceService(uow_factory, vault, evidence, clock)

    async def execute(
        self,
        action: Action,
        attempt: int,
        context: ExecutionContext | None = None,
    ) -> ExecutorResult:
        if context is None:
            raise ValueError("Browser capture requires execution context")
        observation_id = ObservationId(deterministic_id("dnoscanner.browser.observation.v1", (str(action.id), attempt)))
        existing = await self._existing_result(context, action, observation_id)
        if existing is not None:
            return existing
        try:
            parameters = action.spec.parameters
            origin = Origin.parse(action.spec.target)
            path = self._string(parameters, "path")
            role = self._string(parameters, "role")
            full_page = self._boolean(parameters, "full_page")
            trace = self._boolean(parameters, "trace")
            timeout_seconds = self._number(parameters, "timeout_seconds")
            max_requests = self._integer(parameters, "max_requests")
            evidence_role = EvidenceRole(self._string(parameters, "evidence_role"))
            session = None
            storage_state = {}
            secrets: list[bytes] = []
            if role != "anonymous":
                session = await self._sessions.prepare(
                    context.workspace_id,
                    action.engagement_id,
                    origin,
                    role,
                    actor="executor",
                    correlation_id=context.correlation_id,
                )
                storage_state = await self._storage_state(session)
                secrets = [
                    await self._vault.material(reference, capability="browser.use")
                    for reference in session.all_secret_refs
                ]
            capture = await self._engine.capture(
                BrowserCaptureRequest(
                    workspace_id=context.workspace_id,
                    engagement_id=action.engagement_id,
                    url=f"{origin.key}{path}",
                    role=role,
                    scope=context.scope,
                    storage_state=storage_state,
                    full_page=full_page,
                    trace=trace,
                    timeout_seconds=timeout_seconds,
                    max_requests=max_requests,
                )
            )
            evidence = await self._capture_evidence(
                context,
                action,
                capture,
                role,
                session,
                evidence_role,
                secrets,
            )
            source_evidence = next(
                item for item in evidence if item.artifact.media_type == "text/html" and item.redaction_of is None
            )
            surface = await self._surface.capture(
                context,
                action,
                capture,
                source_evidence.id,
                AssetId(deterministic_id("dnoscanner.asset.v1", (str(action.engagement_id), origin.key))),
            )
            observation = Observation(
                id=observation_id,
                engagement_id=action.engagement_id,
                action_id=action.id,
                source="browser.playwright",
                observed_at=self._clock.now(),
                evidence_ids=tuple(item.id for item in evidence),
                summary=(
                    f"Browser GET {path} returned {capture.status_code}; console={len(capture.console)} "
                    f"errors={len(capture.page_errors)}; templates={surface.templates}"
                ),
            )
            asset_id = AssetId(deterministic_id("dnoscanner.asset.v1", (str(action.engagement_id), origin.key)))
            coverage_id = await self._coverage(context, action, origin, path, role, asset_id)
            async with self._uow_factory() as uow:
                await self._observations.record_in_transaction(
                    uow,
                    context.workspace_id,
                    observation,
                    anchor_asset_id=asset_id,
                    coverage_id=coverage_id,
                    actor="executor",
                    correlation_id=context.correlation_id,
                )
                await uow.events.append(
                    context.workspace_id,
                    EventEnvelope.create(
                        event_type="browser.captured",
                        schema_version=1,
                        occurred_at=observation.observed_at,
                        workspace_id=context.workspace_id,
                        engagement_id=action.engagement_id,
                        aggregate_type="observation",
                        aggregate_id=observation.id,
                        aggregate_version=1,
                        actor="executor",
                        correlation_id=context.correlation_id,
                        payload={
                            "action_id": str(action.id),
                            "status_code": capture.status_code,
                            "request_count": capture.request_count,
                            "console_count": len(capture.console),
                            "page_error_count": len(capture.page_errors),
                            "trace": capture.trace is not None,
                            "templates": surface.templates,
                            "links": surface.links,
                            "forms": surface.forms,
                            "out_of_scope": surface.out_of_scope,
                            "evidence_ids": [str(item.id) for item in evidence],
                        },
                    ),
                )
                await uow.commit()
            return ExecutorResult(
                outcome=ExecutorOutcome.SUCCEEDED,
                actual=Usage(actions=1, requests=capture.request_count),
                receipt=Fingerprint.create("dnoscanner.browser.receipt.v1", str(observation_id)).value,
                observation_id=observation_id,
            )
        except Exception as exc:
            return ExecutorResult(
                outcome=ExecutorOutcome.FAILED,
                reason=f"Browser capture failed: {type(exc).__name__}",
            )

    async def _capture_evidence(
        self,
        context: ExecutionContext,
        action: Action,
        capture: BrowserCapture,
        role: str,
        session: Session | None,
        evidence_role: EvidenceRole,
        secrets: list[bytes],
    ) -> list[Evidence]:
        session_version = str(session.version) if session is not None else "anonymous"
        asset_id = AssetId(
            deterministic_id("dnoscanner.asset.v1", (str(action.engagement_id), Origin.parse(action.spec.target).key))
        )
        artifacts: list[tuple[str, bytes, str, EvidenceRole]] = [
            ("screenshot", capture.screenshot, "image/png", evidence_role),
            ("dom", capture.dom, "text/html", evidence_role),
        ]
        console = {
            "console": [item.model_dump(mode="json") for item in capture.console],
            "page_errors": list(capture.page_errors),
        }
        console_bytes = canonical_json(console).encode("utf-8")
        artifacts.append(("console", console_bytes, "application/json", EvidenceRole.CONTEXT))
        metadata = {
            "final_url": self._redact_text(capture.final_url, secrets).decode("utf-8"),
            "title": self._redact_text(capture.title, secrets).decode("utf-8"),
            "status_code": capture.status_code,
            "request_count": capture.request_count,
            "target_build": capture.target_build,
        }
        artifacts.append(
            ("metadata", canonical_json(metadata).encode("utf-8"), "application/json", EvidenceRole.CONTEXT)
        )
        if capture.trace is not None:
            artifacts.append(("trace", capture.trace, "application/zip", EvidenceRole.CONTEXT))
        result = []
        for kind, payload, media_type, item_role in artifacts:
            raw = await self._capture(
                context,
                action,
                kind,
                payload,
                media_type,
                role,
                item_role,
                asset_id,
                capture.target_build,
                session_version,
            )
            result.append(raw)
            if kind in {"dom", "console"}:
                redacted = await self._capture(
                    context,
                    action,
                    f"{kind}.redacted",
                    self._redact_bytes(payload, secrets),
                    media_type,
                    role,
                    item_role,
                    asset_id,
                    capture.target_build,
                    session_version,
                    redaction_of=raw.id,
                )
                result.append(redacted)
        return result

    async def _capture(
        self,
        context: ExecutionContext,
        action: Action,
        kind: str,
        payload: bytes,
        media_type: str,
        role: str,
        evidence_role: EvidenceRole,
        asset_id: AssetId,
        target_build: str,
        session_version: str,
        *,
        redaction_of: EvidenceId | None = None,
    ) -> Evidence:
        return await self._evidence.capture(
            context.workspace_id,
            action.engagement_id,
            payload,
            media_type,
            role,
            evidence_role,
            "browser.playwright",
            source_action_id=action.id,
            asset_ids=(asset_id,),
            scope_version=context.scope.version,
            target_build=target_build,
            session_version=session_version,
            acl=("sensitive", role),
            evidence_id=EvidenceId(deterministic_id("dnoscanner.browser.evidence.v1", (str(action.id), kind))),
            artifact_id=ArtifactId(deterministic_id("dnoscanner.browser.artifact.v1", (str(action.id), kind))),
            redaction_of=redaction_of,
            actor="executor",
            correlation_id=context.correlation_id,
        )

    async def _storage_state(self, session: Session) -> dict[str, object]:
        cookies = []
        local_storage = []
        for credential in session.credentials:
            value = (await self._vault.material(credential.secret_ref, capability="browser.use")).decode("utf-8")
            if credential.kind == "cookie":
                cookies.append(
                    {
                        "name": credential.name,
                        "value": value,
                        "domain": credential.domain,
                        "path": credential.path,
                        "expires": -1,
                        "httpOnly": False,
                        "secure": session.origin.scheme == "https",
                        "sameSite": "Lax",
                    }
                )
            elif credential.kind == "storage" and credential.path == session.origin.key:
                local_storage.append({"name": credential.name, "value": value})
        return {
            "cookies": cookies,
            "origins": [{"origin": session.origin.key, "localStorage": local_storage}],
        }

    async def _coverage(
        self,
        context: ExecutionContext,
        action: Action,
        origin: Origin,
        path: str,
        role: str,
        asset_id: AssetId,
    ) -> CoverageId:
        cell = WebCoverageCell(asset_id, path, "GET", role, "unassessed")
        async with self._uow_factory() as uow:
            records = await uow.coverage.list(context.workspace_id, action.engagement_id)
            coverage = next((item for item in records if item.cell == cell), None)
            if coverage is None:
                coverage = CoverageRecord(
                    CoverageId(deterministic_id("dnoscanner.coverage.browser.v1", (str(action.id), role))),
                    action.engagement_id,
                    cell,
                    CoverageState.UNEXPLORED,
                )
                await uow.coverage.add(context.workspace_id, coverage)
            await uow.commit()
        return coverage.id

    async def _existing_result(
        self,
        context: ExecutionContext,
        action: Action,
        observation_id: ObservationId,
    ) -> ExecutorResult | None:
        async with self._uow_factory() as uow:
            observation = await uow.observations.get(context.workspace_id, observation_id)
            events = await uow.events.list(context.workspace_id, action.engagement_id)
            await uow.commit()
        if observation is None:
            return None
        request_count = next(
            (
                event.payload.get("request_count", 1)
                for event in reversed(events)
                if event.event_type == "browser.captured" and event.aggregate_id == observation.id
            ),
            1,
        )
        if not isinstance(request_count, int):
            request_count = 1
        return ExecutorResult(
            outcome=ExecutorOutcome.SUCCEEDED,
            actual=Usage(actions=1, requests=request_count),
            receipt=Fingerprint.create("dnoscanner.browser.receipt.v1", str(observation_id)).value,
            observation_id=observation_id,
        )

    @staticmethod
    def _redact_bytes(payload: bytes, secrets: list[bytes]) -> bytes:
        result = payload
        for secret in sorted((item for item in secrets if item), key=len, reverse=True):
            result = result.replace(secret, b"[redacted]")
        return result

    @classmethod
    def _redact_text(cls, value: str, secrets: list[bytes]) -> bytes:
        redacted = cls._redact_bytes(value.encode("utf-8"), secrets)
        parsed = urlsplit(redacted.decode("utf-8"))
        query = urlencode(
            [
                (
                    name,
                    "[redacted]"
                    if any(marker in name.lower() for marker in ("token", "secret", "password", "session"))
                    else item,
                )
                for name, item in parse_qsl(parsed.query, keep_blank_values=True)
            ]
        )
        return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, query, "")).encode("utf-8")

    @staticmethod
    def _string(parameters: dict[str, object], name: str) -> str:
        value = parameters.get(name)
        if not isinstance(value, str) or not value:
            raise ValueError(f"Browser parameter {name} must be a string")
        return value

    @staticmethod
    def _boolean(parameters: dict[str, object], name: str) -> bool:
        value = parameters.get(name)
        if not isinstance(value, bool):
            raise ValueError(f"Browser parameter {name} must be boolean")
        return value

    @staticmethod
    def _number(parameters: dict[str, object], name: str) -> float:
        value = parameters.get(name)
        if not isinstance(value, int | float) or isinstance(value, bool):
            raise ValueError(f"Browser parameter {name} must be numeric")
        return float(value)

    @staticmethod
    def _integer(parameters: dict[str, object], name: str) -> int:
        value = parameters.get(name)
        if not isinstance(value, int) or isinstance(value, bool):
            raise ValueError(f"Browser parameter {name} must be an integer")
        return value
