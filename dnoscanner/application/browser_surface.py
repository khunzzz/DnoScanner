from __future__ import annotations

from collections.abc import Callable
from urllib.parse import parse_qsl, urlencode, urlsplit

from pydantic import BaseModel, ConfigDict

from dnoscanner.application.evidence import EvidenceService
from dnoscanner.application.har import SENSITIVE_NAMES
from dnoscanner.application.unit_of_work import UnitOfWork
from dnoscanner.contracts.browser import BrowserCapture
from dnoscanner.contracts.traffic import BodySpec, QueryParam, RequestTemplate, ValueSpec
from dnoscanner.domain.common import canonical_json, deterministic_id
from dnoscanner.domain.coverage import CoverageRecord, CoverageState, WebCoverageCell
from dnoscanner.domain.engagement import Origin
from dnoscanner.domain.evidence import EvidenceRole
from dnoscanner.domain.execution import Action
from dnoscanner.domain.ids import ArtifactId, AssetId, CoverageId, EvidenceId, RequestTemplateId
from dnoscanner.ports.clock import Clock
from dnoscanner.ports.execution import ExecutionContext
from dnoscanner.ports.secrets import SecretVault


class BrowserSurfaceResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    templates: int = 0
    links: int = 0
    forms: int = 0
    out_of_scope: int = 0


class BrowserSurfaceService:
    def __init__(
        self,
        uow_factory: Callable[[], UnitOfWork],
        vault: SecretVault,
        evidence: EvidenceService,
        clock: Clock,
    ) -> None:
        self._uow_factory = uow_factory
        self._vault = vault
        self._evidence_service = evidence
        self._clock = clock

    async def capture(
        self,
        context: ExecutionContext,
        action: Action,
        capture: BrowserCapture,
        source_evidence_id: EvidenceId,
        asset_id: AssetId,
    ) -> BrowserSurfaceResult:
        result = BrowserSurfaceResult(links=len(capture.links), forms=len(capture.forms))
        async with self._uow_factory() as uow:
            for url, method, fields in self._targets(capture):
                try:
                    parsed = urlsplit(url)
                    origin = Origin.parse(f"{parsed.scheme}://{parsed.netloc}")
                except ValueError:
                    result = self._out_of_scope(result)
                    continue
                if not context.scope.allows_origin(origin, self._clock.now()):
                    result = self._out_of_scope(result)
                    continue
                path = parsed.path or "/"
                if not path.startswith("/") or path.startswith("//"):
                    result = self._out_of_scope(result)
                    continue
                query = []
                for name, value in parse_qsl(parsed.query, keep_blank_values=True):
                    query.append(QueryParam(name=name, value=await self._value(context, action, name, value)))
                body = await self._body(uow, context, action, method, path, fields, asset_id, capture.target_build)
                template_id = RequestTemplateId(
                    deterministic_id(
                        "dnoscanner.browser.template.v1",
                        (
                            str(action.engagement_id),
                            origin.key,
                            method,
                            path,
                            canonical_json(
                                [
                                    {
                                        "name": item.name,
                                        "value": item.value.value,
                                        "secret": item.value.secret_ref.key if item.value.secret_ref else None,
                                    }
                                    for item in query
                                ]
                            ),
                            str(body.artifact.id) if body is not None else None,
                        ),
                    )
                )
                if await uow.request_templates.get(context.workspace_id, template_id) is not None:
                    continue
                template = RequestTemplate(
                    id=template_id,
                    engagement_id=action.engagement_id,
                    origin=origin,
                    method=method,
                    path=path,
                    query=tuple(query),
                    body=body,
                    source_evidence_id=source_evidence_id,
                    source_role=str(action.spec.parameters.get("role", "anonymous")),
                    created_at=self._clock.now(),
                )
                await uow.request_templates.add(context.workspace_id, template)
                await self._coverage(uow, context, action, template, asset_id)
                result = result.model_copy(update={"templates": result.templates + 1})
            await uow.commit()
        return result

    def _targets(self, capture: BrowserCapture) -> list[tuple[str, str, tuple[str, ...]]]:
        targets: list[tuple[str, str, tuple[str, ...]]] = [(url, "GET", ()) for url in capture.links]
        targets.extend(
            (form.action, form.method, form.fields) for form in capture.forms if form.method in {"GET", "POST"}
        )
        return targets

    async def _value(self, context: ExecutionContext, action: Action, name: str, value: str) -> ValueSpec:
        if not _sensitive(name):
            return ValueSpec(value=value)
        reference = await self._vault.create(
            action.engagement_id,
            value.encode(),
            secret_id=deterministic_id(
                "dnoscanner.browser.query-secret.v1",
                (str(action.engagement_id), name, value),
            ).hex,
        )
        return ValueSpec(secret_ref=reference)

    async def _body(
        self,
        uow: UnitOfWork,
        context: ExecutionContext,
        action: Action,
        method: str,
        path: str,
        fields: tuple[str, ...],
        asset_id: AssetId,
        target_build: str,
    ) -> BodySpec | None:
        if method != "POST" or not fields:
            return None
        payload = urlencode([(name, "") for name in fields]).encode()
        identity = (
            str(action.engagement_id),
            path,
            str(action.spec.parameters.get("role", "anonymous")),
            canonical_json(fields),
        )
        evidence_id = EvidenceId(deterministic_id("dnoscanner.browser.form.evidence.v1", identity))
        artifact_id = ArtifactId(deterministic_id("dnoscanner.browser.form.artifact.v1", identity))
        evidence = await self._evidence_service.prepare(
            action.engagement_id,
            payload,
            "application/x-www-form-urlencoded",
            "browser.form",
            EvidenceRole.CONTEXT,
            "browser.form",
            source_action_id=action.id,
            asset_ids=(asset_id,),
            scope_version=context.scope.version,
            target_build=target_build,
            session_version=str(action.spec.parameters.get("role", "anonymous")),
            acl=("sensitive",),
            evidence_id=evidence_id,
            artifact_id=artifact_id,
        )
        persisted = await self._evidence_service.persist(
            uow,
            context.workspace_id,
            evidence,
            actor="executor",
            correlation_id=context.correlation_id,
        )
        return BodySpec(artifact=persisted.artifact, media_type="application/x-www-form-urlencoded")

    async def _coverage(
        self,
        uow: UnitOfWork,
        context: ExecutionContext,
        action: Action,
        template: RequestTemplate,
        asset_id: AssetId,
    ) -> None:
        role = str(action.spec.parameters.get("role", "anonymous"))
        cell = WebCoverageCell(asset_id, template.path, template.method, role, "unassessed")
        records = await uow.coverage.list(context.workspace_id, action.engagement_id)
        if any(item.cell == cell for item in records):
            return
        await uow.coverage.add(
            context.workspace_id,
            CoverageRecord(
                CoverageId(deterministic_id("dnoscanner.browser.coverage.v1", (str(template.id), role))),
                action.engagement_id,
                cell,
                CoverageState.UNEXPLORED,
            ),
        )

    @staticmethod
    def _out_of_scope(result: BrowserSurfaceResult) -> BrowserSurfaceResult:
        return result.model_copy(update={"out_of_scope": result.out_of_scope + 1})


def _sensitive(name: str) -> bool:
    normalized = name.lower().replace("-", "_")
    return normalized in SENSITIVE_NAMES or any(
        part in normalized for part in ("token", "password", "secret", "session")
    )
