from __future__ import annotations

import base64
import json
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import UUID

from dnoscanner.application.errors import AggregateAlreadyExists, AggregateNotFound
from dnoscanner.application.evidence import EvidenceService
from dnoscanner.application.observations import ObservationService
from dnoscanner.application.unit_of_work import UnitOfWork
from dnoscanner.contracts.events import EventEnvelope
from dnoscanner.contracts.har import HarEntry, HarNameValue
from dnoscanner.contracts.traffic import (
    BodyReplacement,
    BodySpec,
    HarImportReceipt,
    HarImportResult,
    HeaderSpec,
    QueryParam,
    RequestTemplate,
    ValueSpec,
)
from dnoscanner.domain.common import Fingerprint, canonical_json, deterministic_id
from dnoscanner.domain.coverage import CoverageRecord, CoverageState, WebCoverageCell
from dnoscanner.domain.engagement import Engagement, Origin
from dnoscanner.domain.errors import InvariantViolation
from dnoscanner.domain.evidence import ArtifactRef, EvidenceRole
from dnoscanner.domain.execution import Observation
from dnoscanner.domain.graphs import GraphDelta, GraphEdge, GraphNode, Provenance, ProvenanceStatus
from dnoscanner.domain.ids import (
    ArtifactId,
    AssetId,
    CoverageId,
    EngagementId,
    EvidenceId,
    GraphEdgeId,
    GraphNodeId,
    ImportId,
    ObservationId,
    RequestTemplateId,
    SessionId,
    WorkspaceId,
)
from dnoscanner.domain.secrets import SecretRef
from dnoscanner.domain.session import Session
from dnoscanner.ports.artifacts import ArtifactStore
from dnoscanner.ports.clock import Clock
from dnoscanner.ports.importers import HarParser
from dnoscanner.ports.secrets import SecretVault

SENSITIVE_NAMES = {
    "authorization",
    "proxy_authorization",
    "cookie",
    "set_cookie",
    "x_api_key",
    "api_key",
    "password",
    "passwd",
    "secret",
    "token",
    "access_token",
    "refresh_token",
    "id_token",
    "code",
    "otp",
    "csrf",
    "xsrf",
}


def _sensitive(name: str) -> bool:
    normalized = name.lower().replace("-", "_")
    return normalized in SENSITIVE_NAMES or any(
        part in normalized for part in ("token", "password", "secret", "session")
    )


def _origin(url: str) -> Origin:
    parsed = urlsplit(url)
    if parsed.username or parsed.password or parsed.fragment:
        raise InvariantViolation("HAR URL cannot contain credentials or fragment")
    host = parsed.hostname
    if parsed.scheme not in {"http", "https"} or host is None:
        raise InvariantViolation("HAR request must use an HTTP(S) URL")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    return Origin(parsed.scheme, host.rstrip(".").encode("idna").decode("ascii").lower(), port)


def _placeholder(reference: SecretRef) -> str:
    return f"__DNOSCANNER_SECRET_{reference.id}_{reference.version}__"


def _redacted_url(value: str) -> str:
    if not value:
        return value
    parsed = urlsplit(value)
    query = urlencode(
        [
            (name, "[redacted]" if _sensitive(name) else item)
            for name, item in parse_qsl(parsed.query, keep_blank_values=True)
        ]
    )
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, query, ""))


@dataclass(frozen=True, slots=True)
class _EntryImport:
    template: RequestTemplate | None
    observation: Observation
    asset_id: AssetId
    delta: GraphDelta
    artifact: ArtifactRef | None
    secret_refs: tuple[SecretRef, ...]
    in_scope: bool


class HarImportService:
    def __init__(
        self,
        uow_factory: Callable[[], UnitOfWork],
        parser: HarParser,
        vault: SecretVault,
        artifacts: ArtifactStore,
        evidence: EvidenceService,
        observations: ObservationService,
        clock: Clock,
    ) -> None:
        self._uow_factory = uow_factory
        self._parser = parser
        self._vault = vault
        self._artifacts = artifacts
        self._evidence = evidence
        self._observations = observations
        self._clock = clock

    async def import_bytes(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        payload: bytes,
        *,
        role: str,
        actor: str,
        correlation_id: UUID,
    ) -> HarImportResult:
        if len(payload) > self._parser.max_bytes:
            raise ValueError(f"HAR exceeds {self._parser.max_bytes} bytes")
        source_hash = Fingerprint.for_bytes(payload)
        duplicate = await self._find_receipt(workspace_id, engagement_id, source_hash)
        if duplicate is not None:
            return HarImportResult(
                receipt=duplicate,
                entries=len(duplicate.observation_ids),
                imported_entries=len(duplicate.request_template_ids),
                out_of_scope_entries=len(duplicate.observation_ids) - len(duplicate.request_template_ids),
                duplicate=True,
            )
        document = self._parser.parse(payload)
        now = self._clock.now()
        engagement = await self._get_engagement(workspace_id, engagement_id)
        import_id = ImportId(deterministic_id("dnoscanner.har.import.v1", (str(engagement_id), source_hash.value)))
        raw_evidence_id = EvidenceId(deterministic_id("dnoscanner.har.raw.v1", str(import_id)))
        redacted_evidence_id = EvidenceId(deterministic_id("dnoscanner.har.redacted.v1", str(import_id)))
        entries: list[_EntryImport] = []
        redacted_entries: list[dict[str, object]] = []
        body_artifacts: list[ArtifactRef] = []
        for index, entry in enumerate(document.log.entries):
            try:
                imported, redacted = await self._import_entry(
                    engagement,
                    entry,
                    index,
                    source_hash,
                    redacted_evidence_id,
                    role,
                    now,
                )
            except (ValueError, UnicodeError) as exc:
                raise ValueError(f"Invalid HAR entry {index}: {exc}") from exc
            entries.append(imported)
            redacted_entries.append(redacted)
            if imported.artifact is not None:
                body_artifacts.append(imported.artifact)

        redacted_document = json.loads(document.model_dump_json())
        redacted_document["log"]["entries"] = redacted_entries
        redacted_bytes = canonical_json(redacted_document).encode("utf-8")
        raw = await self._evidence.prepare(
            engagement_id,
            payload,
            "application/har+json",
            role,
            EvidenceRole.CONTEXT,
            "import.har",
            source_action_id=None,
            asset_ids=(),
            scope_version=engagement.scope.version,
            target_build="unknown",
            session_version="unknown",
            acl=("sensitive", role),
            evidence_id=raw_evidence_id,
            artifact_id=ArtifactId(deterministic_id("dnoscanner.har.raw.artifact.v1", str(import_id))),
        )
        redacted_evidence = await self._evidence.prepare(
            engagement_id,
            redacted_bytes,
            "application/har+json",
            role,
            EvidenceRole.CONTEXT,
            "import.har",
            source_action_id=None,
            asset_ids=(),
            scope_version=engagement.scope.version,
            target_build="unknown",
            session_version="unknown",
            evidence_id=redacted_evidence_id,
            artifact_id=ArtifactId(deterministic_id("dnoscanner.har.redacted.artifact.v1", str(import_id))),
            redaction_of=raw_evidence_id,
        )
        receipt = HarImportReceipt(
            id=import_id,
            engagement_id=engagement_id,
            source_hash=source_hash,
            raw_evidence_id=raw.id,
            redacted_evidence_id=redacted_evidence.id,
            request_template_ids=tuple(item.template.id for item in entries if item.template is not None),
            observation_ids=tuple(item.observation.id for item in entries),
            session_ids=tuple(
                SessionId(deterministic_id("dnoscanner.session.v1", (str(engagement_id), role, origin.key)))
                for origin in sorted(
                    {item.template.origin for item in entries if item.template is not None}, key=lambda x: x.key
                )
            ),
            created_at=now,
        )
        try:
            async with self._uow_factory() as uow:
                existing = await uow.imports.get_by_source(workspace_id, engagement_id, source_hash)
                if existing is not None:
                    return HarImportResult(
                        receipt=existing,
                        entries=len(existing.observation_ids),
                        imported_entries=len(existing.request_template_ids),
                        out_of_scope_entries=len(existing.observation_ids) - len(existing.request_template_ids),
                        duplicate=True,
                    )
                current = await uow.engagements.get(workspace_id, engagement_id)
                if current is None:
                    raise AggregateNotFound("engagement", engagement_id)
                await self._evidence.persist(uow, workspace_id, raw, actor=actor, correlation_id=correlation_id)
                await self._evidence.persist(
                    uow, workspace_id, redacted_evidence, actor=actor, correlation_id=correlation_id
                )
                for artifact in body_artifacts:
                    if await uow.artifacts.get(workspace_id, artifact.id) is None:
                        await uow.artifacts.add(workspace_id, artifact)
                for item in entries:
                    if (
                        item.template is not None
                        and await uow.request_templates.get(workspace_id, item.template.id) is None
                    ):
                        await uow.request_templates.add(workspace_id, item.template)
                    if item.in_scope and item.template is not None:
                        await self._ensure_coverage(uow, workspace_id, item)
                    await self._observations.record_in_transaction(
                        uow,
                        workspace_id,
                        item.observation,
                        anchor_asset_id=item.asset_id,
                        asset_delta=item.delta,
                        actor=actor,
                        correlation_id=correlation_id,
                    )
                await self._persist_sessions(
                    uow, workspace_id, engagement_id, role, entries, now, actor, correlation_id
                )
                await uow.imports.add(workspace_id, receipt)
                await uow.events.append(
                    workspace_id,
                    EventEnvelope.create(
                        event_type="har.imported",
                        schema_version=1,
                        occurred_at=now,
                        workspace_id=workspace_id,
                        engagement_id=engagement_id,
                        aggregate_type="har_import",
                        aggregate_id=receipt.id,
                        aggregate_version=1,
                        actor=actor,
                        correlation_id=correlation_id,
                        payload={
                            "entries": len(entries),
                            "request_templates": len(receipt.request_template_ids),
                            "source_hash": source_hash.value,
                        },
                    ),
                )
                await uow.commit()
        except AggregateAlreadyExists:
            existing = await self._find_receipt(workspace_id, engagement_id, source_hash)
            if existing is None:
                raise
            return HarImportResult(
                receipt=existing,
                entries=len(existing.observation_ids),
                imported_entries=len(existing.request_template_ids),
                out_of_scope_entries=len(existing.observation_ids) - len(existing.request_template_ids),
                duplicate=True,
            )
        return HarImportResult(
            receipt=receipt,
            entries=len(entries),
            imported_entries=len(receipt.request_template_ids),
            out_of_scope_entries=len(entries) - len(receipt.request_template_ids),
            duplicate=False,
        )

    async def _import_entry(
        self,
        engagement: Engagement,
        entry: HarEntry,
        index: int,
        source_hash: Fingerprint,
        evidence_id: EvidenceId,
        role: str,
        now: datetime,
    ) -> tuple[_EntryImport, dict[str, object]]:
        origin = _origin(entry.request.url)
        parsed_url = urlsplit(entry.request.url)
        path = parsed_url.path or "/"
        in_scope = engagement.scope.allows_origin(origin, now)
        method = entry.request.method.upper()
        redacted = json.loads(entry.model_dump_json())
        secret_refs: list[SecretRef] = []
        headers: list[HeaderSpec] = []
        redacted_headers: list[dict[str, str]] = []
        grouped_headers: dict[str, list[HarNameValue]] = defaultdict(list)
        for header in entry.request.headers:
            grouped_headers[header.name.lower()].append(header)
        if entry.request.cookies and "cookie" not in grouped_headers:
            grouped_headers["cookie"].append(
                HarNameValue(
                    name="Cookie", value="; ".join(f"{item.name}={item.value}" for item in entry.request.cookies)
                )
            )
        for name, values in grouped_headers.items():
            combined = ("; " if name == "cookie" else ", ").join(item.value for item in values)
            value = await self._value_spec(
                engagement.id, combined, in_scope, source_hash, index, f"header:{name}", secret_refs
            )
            if name not in {"host", "content-length", "connection", "transfer-encoding", "upgrade"}:
                headers.append(HeaderSpec(name=values[0].name, value=value))
            redacted_headers.append({"name": values[0].name, "value": self._public_value(value)})
        redacted["request"]["headers"] = redacted_headers
        redacted["request"]["cookies"] = [{"name": item.name, "value": "[redacted]"} for item in entry.request.cookies]
        source_query = entry.request.queryString or tuple(
            HarNameValue(name=name, value=value) for name, value in parse_qsl(parsed_url.query, keep_blank_values=True)
        )
        query: list[QueryParam] = []
        redacted_query: list[dict[str, str]] = []
        for parameter in source_query:
            value = await self._value_spec(
                engagement.id,
                parameter.value,
                in_scope,
                source_hash,
                index,
                f"query:{parameter.name}",
                secret_refs,
            )
            query.append(QueryParam(name=parameter.name, value=value))
            redacted_query.append({"name": parameter.name, "value": self._public_value(value)})
        redacted["request"]["queryString"] = redacted_query
        safe_query = urlencode([(item["name"], item["value"]) for item in redacted_query])
        redacted["request"]["url"] = urlunsplit((parsed_url.scheme, parsed_url.netloc, path, safe_query, ""))
        if entry.request.postData is not None:
            redacted["request"]["postData"] = {
                "mimeType": entry.request.postData.mimeType,
                "text": "",
                "encoding": None,
            }

        body_spec: BodySpec | None = None
        artifact: ArtifactRef | None = None
        if in_scope and entry.request.postData is not None and entry.request.postData.text:
            body_spec, artifact, redacted_body = await self._body_spec(
                engagement.id,
                entry,
                index,
                source_hash,
                role,
                now,
                secret_refs,
            )
            redacted["request"]["postData"]["text"] = redacted_body.decode("utf-8")
            redacted["request"]["postData"]["encoding"] = None
        elif entry.request.postData is not None and entry.request.postData.text:
            redacted["request"]["postData"]["text"] = "[redacted]"
            redacted["request"]["postData"]["encoding"] = None
        redacted_response_headers = []
        for header in entry.response.headers:
            if _sensitive(header.name):
                if in_scope:
                    reference = await self._create_secret(
                        engagement.id,
                        source_hash,
                        index,
                        f"response-header:{header.name.lower()}",
                        header.value.encode("utf-8"),
                    )
                    secret_refs.append(reference)
                response_value = "[redacted]"
            else:
                response_value = _redacted_url(header.value) if header.name.lower() == "location" else header.value
            redacted_response_headers.append({"name": header.name, "value": response_value})
        redacted["response"]["headers"] = redacted_response_headers
        redacted["response"]["cookies"] = [
            {"name": item.name, "value": "[redacted]"} for item in entry.response.cookies
        ]
        redacted["response"]["redirectURL"] = _redacted_url(entry.response.redirectURL)
        if redacted["response"]["content"].get("text") is not None:
            redacted["response"]["content"]["text"] = "[removed]"
            redacted["response"]["content"]["encoding"] = None

        template_id = RequestTemplateId(
            deterministic_id("dnoscanner.request_template.v1", (str(engagement.id), source_hash.value, index))
        )
        template = None
        if in_scope:
            template = RequestTemplate(
                id=template_id,
                engagement_id=engagement.id,
                origin=origin,
                method=method,
                path=path,
                query=tuple(query),
                headers=tuple(headers),
                body=body_spec,
                source_evidence_id=evidence_id,
                source_role=role,
                created_at=now,
            )
        asset_id = AssetId(deterministic_id("dnoscanner.asset.v1", (str(engagement.id), origin.key)))
        endpoint_id = GraphNodeId(deterministic_id("dnoscanner.endpoint.v1", (str(engagement.id), origin.key, path)))
        operation_id = GraphNodeId(
            deterministic_id("dnoscanner.operation.v1", (str(engagement.id), origin.key, path, method))
        )
        provenance = Provenance("import.har", ProvenanceStatus.OBSERVED, entry.startedDateTime, (evidence_id,))
        asset = GraphNode.create(
            engagement.id,
            "asset",
            f"origin:{origin.key}",
            {"origin": origin.key, "in_scope": in_scope},
            provenance,
        )
        asset = GraphNode(
            id=GraphNodeId(asset_id),
            engagement_id=asset.engagement_id,
            kind=asset.kind,
            natural_key=asset.natural_key,
            attributes=asset.attributes,
            provenance=asset.provenance,
        )
        endpoint = GraphNode.create(
            engagement.id,
            "endpoint",
            f"endpoint:{origin.key}{path}",
            {"origin": origin.key, "path": path},
            provenance,
        )
        endpoint = GraphNode(
            id=endpoint_id,
            engagement_id=endpoint.engagement_id,
            kind=endpoint.kind,
            natural_key=endpoint.natural_key,
            attributes=endpoint.attributes,
            provenance=endpoint.provenance,
        )
        operation = GraphNode.create(
            engagement.id,
            "operation",
            f"operation:{origin.key}{path}:{method}",
            {
                "origin": origin.key,
                "path": path,
                "method": method,
            },
            provenance,
        )
        operation = GraphNode(
            id=operation_id,
            engagement_id=operation.engagement_id,
            kind=operation.kind,
            natural_key=operation.natural_key,
            attributes=operation.attributes,
            provenance=operation.provenance,
        )
        edges: tuple[GraphEdge, ...] = (
            GraphEdge.create(
                engagement.id,
                "has_endpoint",
                asset.id,
                endpoint.id,
                {},
                provenance,
            ),
            GraphEdge.create(engagement.id, "supports", endpoint.id, operation.id, {}, provenance),
        )
        edges = tuple(
            GraphEdge(
                id=GraphEdgeId(
                    deterministic_id(
                        "dnoscanner.edge.v1",
                        (str(engagement.id), edge.kind, str(edge.from_node_id), str(edge.to_node_id)),
                    )
                ),
                engagement_id=edge.engagement_id,
                kind=edge.kind,
                from_node_id=edge.from_node_id,
                to_node_id=edge.to_node_id,
                attributes=edge.attributes,
                provenance=edge.provenance,
            )
            for edge in edges
        )
        observation_id = ObservationId(
            deterministic_id("dnoscanner.har.observation.v1", (str(engagement.id), source_hash.value, index))
        )
        observation = Observation(
            id=observation_id,
            engagement_id=engagement.id,
            action_id=None,
            source="import.har",
            observed_at=entry.startedDateTime,
            evidence_ids=(evidence_id,),
            summary=f"HAR {method} {path} returned {entry.response.status}; in_scope={in_scope}",
        )
        return (
            _EntryImport(
                template=template,
                observation=observation,
                asset_id=asset_id,
                delta=GraphDelta(nodes=(asset, endpoint, operation), edges=edges),
                artifact=artifact,
                secret_refs=tuple(secret_refs),
                in_scope=in_scope,
            ),
            redacted,
        )

    @staticmethod
    def _public_value(value: ValueSpec) -> str:
        return "[redacted]" if value.secret_ref is not None else value.value or ""

    async def _value_spec(
        self,
        engagement_id: EngagementId,
        value: str,
        in_scope: bool,
        source_hash: Fingerprint,
        index: int,
        name: str,
        refs: list[SecretRef],
    ) -> ValueSpec:
        if not _sensitive(name.split(":", 1)[-1]):
            return ValueSpec(value=value)
        if not in_scope:
            return ValueSpec(value="[redacted]")
        reference = await self._create_secret(engagement_id, source_hash, index, name, value.encode("utf-8"))
        refs.append(reference)
        return ValueSpec(secret_ref=reference)

    async def _create_secret(
        self,
        engagement_id: EngagementId,
        source_hash: Fingerprint,
        index: int,
        name: str,
        payload: bytes,
    ) -> SecretRef:
        identifier = deterministic_id("dnoscanner.har.secret.v1", (source_hash.value, index, name)).hex
        return await self._vault.create(engagement_id, payload, secret_id=identifier)

    async def _body_spec(
        self,
        engagement_id: EngagementId,
        entry: HarEntry,
        index: int,
        source_hash: Fingerprint,
        role: str,
        now: datetime,
        refs: list[SecretRef],
    ) -> tuple[BodySpec, ArtifactRef, bytes]:
        post_data = entry.request.postData
        assert post_data is not None
        if post_data.encoding == "base64":
            raw = base64.b64decode(post_data.text, validate=True)
        else:
            raw = post_data.text.encode("utf-8")
        media_type = post_data.mimeType.split(";", 1)[0].strip().lower()
        replacements: list[BodyReplacement] = []
        if media_type == "application/json":
            value = json.loads(raw)
            sanitized = await self._redact_json(value, engagement_id, source_hash, index, "", refs, replacements)
            redacted = canonical_json(sanitized).encode("utf-8")
        elif media_type == "application/x-www-form-urlencoded":
            parameters = []
            for name, item in parse_qsl(raw.decode("utf-8"), keep_blank_values=True):
                if _sensitive(name):
                    reference = await self._vault.create(
                        engagement_id,
                        item.encode("utf-8"),
                        secret_id=deterministic_id(
                            "dnoscanner.har.secret.v1", (source_hash.value, index, f"body:{name}")
                        ).hex,
                    )
                    refs.append(reference)
                    replacements.append(BodyReplacement(pointer=name, secret_ref=reference))
                    item = _placeholder(reference)
                parameters.append((name, item))
            redacted = urlencode(parameters).encode("utf-8")
        else:
            reference = await self._vault.create(
                engagement_id,
                raw,
                secret_id=deterministic_id("dnoscanner.har.secret.v1", (source_hash.value, index, "body:$")).hex,
            )
            refs.append(reference)
            replacements.append(BodyReplacement(pointer="$", secret_ref=reference))
            redacted = _placeholder(reference).encode("utf-8")
        artifact = await self._artifacts.put(
            engagement_id,
            redacted,
            post_data.mimeType,
            role,
            artifact_id=ArtifactId(deterministic_id("dnoscanner.har.body.artifact.v1", (source_hash.value, index))),
            created_at=now,
        )
        return BodySpec(artifact=artifact, media_type=media_type, replacements=tuple(replacements)), artifact, redacted

    async def _redact_json(
        self,
        value: object,
        engagement_id: EngagementId,
        source_hash: Fingerprint,
        index: int,
        pointer: str,
        refs: list[SecretRef],
        replacements: list[BodyReplacement],
    ) -> object:
        if isinstance(value, dict):
            result: dict[str, object] = {}
            for key, item in value.items():
                child = f"{pointer}/{key}"
                if _sensitive(key) and isinstance(item, str | int | float | bool):
                    reference = await self._vault.create(
                        engagement_id,
                        str(item).encode("utf-8"),
                        secret_id=deterministic_id(
                            "dnoscanner.har.secret.v1", (source_hash.value, index, f"body:{child}")
                        ).hex,
                    )
                    refs.append(reference)
                    replacements.append(BodyReplacement(pointer=child, secret_ref=reference))
                    result[key] = _placeholder(reference)
                else:
                    result[key] = await self._redact_json(
                        item, engagement_id, source_hash, index, child, refs, replacements
                    )
            return result
        if isinstance(value, list):
            return [
                await self._redact_json(
                    item, engagement_id, source_hash, index, f"{pointer}/{position}", refs, replacements
                )
                for position, item in enumerate(value)
            ]
        return value

    async def _persist_sessions(
        self,
        uow: UnitOfWork,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        role: str,
        entries: list[_EntryImport],
        now: datetime,
        actor: str,
        correlation_id: UUID,
    ) -> None:
        grouped: dict[Origin, list[SecretRef]] = defaultdict(list)
        for item in entries:
            if item.template is not None:
                grouped[item.template.origin].extend(item.secret_refs)
        for origin, values in grouped.items():
            refs = tuple(sorted({ref.id: ref for ref in values}.values(), key=lambda ref: ref.id))
            session_id = SessionId(deterministic_id("dnoscanner.session.v1", (str(engagement_id), role, origin.key)))
            existing = await uow.sessions.get_by_role_origin(workspace_id, engagement_id, role, origin)
            event_type = "session.created"
            if existing is None:
                session = Session.create(
                    engagement_id,
                    role,
                    origin,
                    refs,
                    session_id=session_id,
                    created_at=now,
                )
                await uow.sessions.add(workspace_id, session)
            else:
                merged = tuple(
                    sorted(
                        {**{ref.id: ref for ref in existing.secret_refs}, **{ref.id: ref for ref in refs}}.values(),
                        key=lambda ref: ref.id,
                    )
                )
                if not existing.can_refresh:
                    continue
                session = existing.rotate(merged, now)
                await uow.sessions.save(workspace_id, session, existing.version)
                event_type = "session.refreshed"
            await uow.events.append(
                workspace_id,
                EventEnvelope.create(
                    event_type=event_type,
                    schema_version=1,
                    occurred_at=now,
                    workspace_id=workspace_id,
                    engagement_id=engagement_id,
                    aggregate_type="session",
                    aggregate_id=session.id,
                    aggregate_version=session.version,
                    actor=actor,
                    correlation_id=correlation_id,
                    payload={"role": role, "origin": origin.key, "session_version": session.version},
                ),
            )

    async def _ensure_coverage(self, uow: UnitOfWork, workspace_id: WorkspaceId, item: _EntryImport) -> None:
        assert item.template is not None
        cell = WebCoverageCell(
            item.asset_id, item.template.path, item.template.method, item.template.source_role, "unassessed"
        )
        existing = await uow.coverage.list(workspace_id, item.template.engagement_id)
        if any(record.cell == cell for record in existing):
            return
        coverage_id = CoverageId(
            deterministic_id(
                "dnoscanner.coverage.v1",
                (str(item.template.engagement_id), str(item.template.id), item.template.source_role),
            )
        )
        await uow.coverage.add(
            workspace_id,
            CoverageRecord(coverage_id, item.template.engagement_id, cell, CoverageState.UNEXPLORED),
        )

    async def _get_engagement(self, workspace_id: WorkspaceId, engagement_id: EngagementId) -> Engagement:
        async with self._uow_factory() as uow:
            engagement = await uow.engagements.get(workspace_id, engagement_id)
            await uow.commit()
        if engagement is None:
            raise AggregateNotFound("engagement", engagement_id)
        return engagement

    async def _find_receipt(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        source_hash: Fingerprint,
    ) -> HarImportReceipt | None:
        async with self._uow_factory() as uow:
            receipt = await uow.imports.get_by_source(workspace_id, engagement_id, source_hash)
            await uow.commit()
        return receipt
