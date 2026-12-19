from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit
from uuid import UUID

from dnoscanner.application.errors import AggregateAlreadyExists, AggregateNotFound
from dnoscanner.application.evidence import EvidenceService
from dnoscanner.application.observations import ObservationService
from dnoscanner.application.unit_of_work import UnitOfWork
from dnoscanner.contracts.events import EventEnvelope
from dnoscanner.contracts.traffic import QueryParam, RequestTemplate, ValueSpec
from dnoscanner.contracts.web import (
    JavaScriptAnalysis,
    OperationKind,
    ReconstructedSource,
    SecretCandidate,
    SecretCandidateMetadata,
    WebImportReceipt,
    WebOperation,
    WebSurfaceResult,
)
from dnoscanner.domain.common import Fingerprint, canonical_json, deterministic_id
from dnoscanner.domain.coverage import CoverageRecord, CoverageState, WebCoverageCell
from dnoscanner.domain.engagement import Engagement, Origin
from dnoscanner.domain.evidence import EvidenceRole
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
    WorkspaceId,
)
from dnoscanner.ports.artifacts import ArtifactStore
from dnoscanner.ports.clock import Clock
from dnoscanner.ports.secrets import SecretVault
from dnoscanner.ports.web import JavaScriptAnalyzer, SourceMapParser


def _origin(value: str) -> Origin:
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or parsed.hostname is None:
        raise ValueError("Web source must have an HTTP(S) origin")
    if parsed.username or parsed.password:
        raise ValueError("Web source URL cannot contain credentials")
    return Origin(
        parsed.scheme,
        parsed.hostname.rstrip(".").encode("idna").decode("ascii").lower(),
        parsed.port or (443 if parsed.scheme == "https" else 80),
    )


def _redacted_url(value: str) -> str:
    parsed = urlsplit(value)
    query = urlencode(
        [
            (name, "[redacted]" if _secret_name(name) else item)
            for name, item in parse_qsl(parsed.query, keep_blank_values=True)
        ]
    )
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, query, ""))


def _secret_name(name: str) -> bool:
    normalized = name.lower().replace("-", "_")
    return any(marker in normalized for marker in ("token", "secret", "password", "api_key", "apikey", "session"))


class WebSurfaceService:
    def __init__(
        self,
        uow_factory: Callable[[], UnitOfWork],
        analyzer: JavaScriptAnalyzer,
        source_maps: SourceMapParser,
        vault: SecretVault,
        artifacts: ArtifactStore,
        evidence: EvidenceService,
        observations: ObservationService,
        clock: Clock,
    ) -> None:
        self._uow_factory = uow_factory
        self._analyzer = analyzer
        self._source_maps = source_maps
        self._vault = vault
        self._artifacts = artifacts
        self._evidence = evidence
        self._observations = observations
        self._clock = clock

    async def analyze(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        payload: bytes,
        *,
        source_url: str,
        role: str,
        source_map: bytes | None = None,
        actor: str,
        correlation_id: UUID,
    ) -> WebSurfaceResult:
        if not payload:
            raise ValueError("JavaScript source must not be empty")
        if len(payload) > 20_000_000:
            raise ValueError("JavaScript source exceeds 20000000 bytes")
        raw_payload = payload if source_map is None else payload + b"\n" + source_map
        source_hash = Fingerprint.for_bytes(raw_payload)
        duplicate = await self._find_duplicate(workspace_id, engagement_id, source_hash, source_url, role)
        if duplicate is not None:
            return duplicate.model_copy(update={"duplicate": True})
        engagement = await self._engagement(workspace_id, engagement_id)
        now = self._clock.now()
        import_id = ImportId(
            deterministic_id(
                "dnoscanner.web.import.v1",
                (str(engagement_id), source_hash.value, source_url, role),
            )
        )
        raw_evidence_id = EvidenceId(deterministic_id("dnoscanner.web.raw.v1", str(import_id)))
        report_evidence_id = EvidenceId(deterministic_id("dnoscanner.web.report.v1", str(import_id)))
        analysis = self._analyzer.analyze(payload)
        map_payload = source_map if source_map is not None else self._source_maps.inline(payload)
        analysis, reconstructed = await self._reconstruct_sources(
            engagement_id,
            import_id,
            map_payload,
            analysis,
            role,
            now,
        )

        secret_metadata = await self._vault_candidates(engagement_id, import_id, analysis.secret_candidates)
        templates, out_of_scope = await self._templates(
            engagement,
            import_id,
            raw_evidence_id,
            analysis.operations,
            source_url,
            role,
            now,
            secret_metadata,
        )
        report_payload = self._report(analysis, secret_metadata, reconstructed)
        raw = await self._evidence.prepare(
            engagement_id,
            raw_payload,
            "application/javascript",
            role,
            EvidenceRole.CONTEXT,
            "analysis.javascript",
            source_action_id=None,
            asset_ids=(self._asset_id(engagement_id, _origin(source_url)),),
            scope_version=engagement.scope.version,
            target_build="unknown",
            session_version="unknown",
            acl=("sensitive", role),
            evidence_id=raw_evidence_id,
            artifact_id=ArtifactId(deterministic_id("dnoscanner.web.raw.artifact.v1", str(import_id))),
        )
        report = await self._evidence.prepare(
            engagement_id,
            report_payload,
            "application/json",
            role,
            EvidenceRole.CONTEXT,
            "analysis.javascript",
            source_action_id=None,
            asset_ids=raw.asset_ids,
            scope_version=engagement.scope.version,
            target_build="unknown",
            session_version="unknown",
            evidence_id=report_evidence_id,
            artifact_id=ArtifactId(deterministic_id("dnoscanner.web.report.artifact.v1", str(import_id))),
            redaction_of=raw_evidence_id,
        )
        observation_id = ObservationId(deterministic_id("dnoscanner.web.observation.v1", str(import_id)))
        result = WebSurfaceResult(
            import_id=import_id,
            source_evidence_id=raw_evidence_id,
            report_evidence_id=report_evidence_id,
            request_template_ids=tuple(template.id for template in templates),
            observation_id=observation_id,
            operation_count=len(analysis.operations),
            out_of_scope_count=out_of_scope,
            secret_candidates=tuple(secret_metadata.values()),
            reconstructed_sources=tuple(reconstructed),
        )
        receipt = WebImportReceipt(
            id=import_id,
            engagement_id=engagement_id,
            source_hash=source_hash,
            source_url=source_url,
            role=role,
            result=result,
            created_at=now,
        )
        observation = Observation(
            id=observation_id,
            engagement_id=engagement_id,
            action_id=None,
            source="import.javascript",
            observed_at=now,
            evidence_ids=(raw_evidence_id, report_evidence_id),
            summary=f"JavaScript analysis extracted {len(analysis.operations)} operations and {len(templates)} replay templates",
        )
        delta = self._graph_delta(engagement, source_url, source_hash, raw_evidence_id, templates, now)
        try:
            async with self._uow_factory() as uow:
                current = await uow.engagements.get(workspace_id, engagement_id)
                if current is None:
                    raise AggregateNotFound("engagement", engagement_id)
                await self._evidence.persist(uow, workspace_id, raw, actor=actor, correlation_id=correlation_id)
                await self._evidence.persist(uow, workspace_id, report, actor=actor, correlation_id=correlation_id)
                for reconstructed_source in reconstructed:
                    if await uow.artifacts.get(workspace_id, reconstructed_source.artifact.id) is None:
                        await uow.artifacts.add(workspace_id, reconstructed_source.artifact)
                for template in templates:
                    if await uow.request_templates.get(workspace_id, template.id) is None:
                        await uow.request_templates.add(workspace_id, template)
                    await self._ensure_coverage(uow, workspace_id, template)
                await self._observations.record_in_transaction(
                    uow,
                    workspace_id,
                    observation,
                    anchor_asset_id=self._asset_id(engagement_id, _origin(source_url)),
                    asset_delta=delta,
                    actor=actor,
                    correlation_id=correlation_id,
                )
                await uow.web_imports.add(workspace_id, receipt)
                await uow.events.append(
                    workspace_id,
                    EventEnvelope.create(
                        event_type="web_surface.analyzed",
                        schema_version=1,
                        occurred_at=now,
                        workspace_id=workspace_id,
                        engagement_id=engagement_id,
                        aggregate_type="web_import",
                        aggregate_id=import_id,
                        aggregate_version=1,
                        actor=actor,
                        correlation_id=correlation_id,
                        payload={
                            "source_hash": source_hash.value,
                            "operations": len(analysis.operations),
                            "request_templates": len(templates),
                            "out_of_scope": out_of_scope,
                            "secret_candidates": len(secret_metadata),
                        },
                    ),
                )
                await uow.commit()
        except AggregateAlreadyExists:
            duplicate = await self._find_duplicate(workspace_id, engagement_id, source_hash, source_url, role)
            if duplicate is None:
                raise
            return duplicate.model_copy(update={"duplicate": True})
        return result

    async def _reconstruct_sources(
        self,
        engagement_id: EngagementId,
        import_id: ImportId,
        map_payload: bytes | None,
        analysis: JavaScriptAnalysis,
        role: str,
        now: datetime,
    ) -> tuple[JavaScriptAnalysis, list[ReconstructedSource]]:
        reconstructed: list[ReconstructedSource] = []
        if map_payload is None:
            return analysis, reconstructed
        document = self._source_maps.parse(map_payload)
        for index, source in enumerate(document.sources):
            if source.content is None:
                continue
            content = source.content.encode("utf-8")
            analysis = self._merge_analysis(analysis, self._analyzer.analyze(content))
            artifact = await self._artifacts.put(
                engagement_id,
                content,
                "text/javascript",
                role,
                acl=("sensitive", role),
                artifact_id=ArtifactId(deterministic_id("dnoscanner.web.source.artifact.v1", (str(import_id), index))),
                created_at=now,
            )
            reconstructed.append(ReconstructedSource(name=source.name, artifact=artifact))
        return analysis, reconstructed

    async def _templates(
        self,
        engagement: Engagement,
        import_id: ImportId,
        evidence_id: EvidenceId,
        operations: tuple[WebOperation, ...],
        source_url: str,
        role: str,
        now: datetime,
        secrets: dict[Fingerprint, SecretCandidateMetadata],
    ) -> tuple[list[RequestTemplate], int]:
        templates: dict[tuple[str, str, str], RequestTemplate] = {}
        out_of_scope = 0
        for operation in operations:
            if operation.kind not in {OperationKind.HTTP, OperationKind.GRAPHQL}:
                continue
            target = urljoin(source_url, operation.url)
            try:
                origin = _origin(target)
            except ValueError:
                out_of_scope += 1
                continue
            if not engagement.scope.allows_origin(origin, now):
                out_of_scope += 1
                continue
            parsed = urlsplit(target)
            query = []
            for name, value in parse_qsl(parsed.query, keep_blank_values=True):
                if _secret_name(name):
                    value_bytes = value.encode("utf-8")
                    fingerprint = Fingerprint.for_bytes(value_bytes)
                    reference = await self._vault.create(
                        engagement.id,
                        value_bytes,
                        secret_id=deterministic_id(
                            "dnoscanner.web.secret.v1", (str(import_id), "query", name, fingerprint.value)
                        ).hex,
                    )
                    if fingerprint not in secrets:
                        secrets[fingerprint] = SecretCandidateMetadata(
                            name=f"query:{name}",
                            fingerprint=fingerprint,
                            line=operation.line,
                            secret_ref=reference,
                        )
                    query.append(QueryParam(name=name, value=ValueSpec(secret_ref=reference)))
                else:
                    query.append(QueryParam(name=name, value=ValueSpec(value=value)))
            query_key = [
                {
                    "name": item.name,
                    "value": item.value.value,
                    "secret": item.value.secret_ref.key if item.value.secret_ref is not None else None,
                }
                for item in query
            ]
            template_id = RequestTemplateId(
                deterministic_id(
                    "dnoscanner.web.template.v1",
                    (
                        str(import_id),
                        operation.method,
                        parsed.path,
                        canonical_json(query_key),
                        operation.operation_name,
                    ),
                )
            )
            templates[(operation.method, origin.key, parsed.path)] = RequestTemplate(
                id=template_id,
                engagement_id=engagement.id,
                origin=origin,
                method=operation.method,
                path=parsed.path or "/",
                query=tuple(query),
                source_evidence_id=evidence_id,
                source_role=role,
                created_at=now,
            )
        return list(templates.values()), out_of_scope

    async def _vault_candidates(
        self,
        engagement_id: EngagementId,
        import_id: ImportId,
        candidates: tuple[SecretCandidate, ...],
    ) -> dict[Fingerprint, SecretCandidateMetadata]:
        result: dict[Fingerprint, SecretCandidateMetadata] = {}
        for candidate in candidates:
            if candidate.fingerprint in result:
                continue
            reference = await self._vault.create(
                engagement_id,
                candidate.value.get_secret_value().encode("utf-8"),
                secret_id=deterministic_id(
                    "dnoscanner.web.secret.v1", (str(import_id), candidate.fingerprint.value)
                ).hex,
            )
            result[candidate.fingerprint] = SecretCandidateMetadata(
                name=candidate.name,
                fingerprint=candidate.fingerprint,
                line=candidate.line,
                secret_ref=reference,
            )
        return result

    def _report(
        self,
        analysis: JavaScriptAnalysis,
        secrets: dict[Fingerprint, SecretCandidateMetadata],
        reconstructed: list[ReconstructedSource],
    ) -> bytes:
        value = analysis.model_dump(mode="json", exclude={"secret_candidates"})
        value["operations"] = [self._public_operation(item) for item in analysis.operations]
        value["auth_flows"] = [self._public_operation(item) for item in analysis.auth_flows]
        value["secret_candidates"] = [item.model_dump(mode="json") for item in secrets.values()]
        value["reconstructed_sources"] = [
            {"name": item.name, "artifact_id": str(item.artifact.id), "sha256": item.artifact.sha256.value}
            for item in reconstructed
        ]
        return canonical_json(value).encode("utf-8")

    @staticmethod
    def _public_operation(operation: WebOperation) -> dict[str, object]:
        return operation.model_copy(update={"url": _redacted_url(operation.url)}).model_dump(mode="json")

    def _graph_delta(
        self,
        engagement: Engagement,
        source_url: str,
        source_hash: Fingerprint,
        evidence_id: EvidenceId,
        templates: list[RequestTemplate],
        now: datetime,
    ) -> GraphDelta:
        source_origin = _origin(source_url)
        source_path = urlsplit(source_url).path or "/"
        asset_id = self._asset_id(engagement.id, source_origin)
        provenance = Provenance("analysis.javascript", ProvenanceStatus.OBSERVED, now, (evidence_id,))
        in_scope = engagement.scope.allows_origin(source_origin, now)
        asset = self._node(
            engagement.id,
            GraphNodeId(asset_id),
            "asset",
            f"origin:{source_origin.key}",
            {"origin": source_origin.key, "in_scope": in_scope},
            provenance,
        )
        javascript_id = GraphNodeId(
            deterministic_id("dnoscanner.javascript.v1", (str(engagement.id), source_origin.key, source_path))
        )
        version_id = GraphNodeId(
            deterministic_id("dnoscanner.javascript.version.v1", (str(engagement.id), source_hash.value))
        )
        javascript = self._node(
            engagement.id,
            javascript_id,
            "javascript",
            f"javascript:{source_origin.key}{source_path}",
            {"origin": source_origin.key, "path": source_path},
            provenance,
        )
        version = self._node(
            engagement.id,
            version_id,
            "javascript_version",
            f"javascript_version:{source_hash.value}",
            {"sha256": source_hash.value, "source_url": _redacted_url(source_url)},
            provenance,
        )
        nodes = [asset, javascript, version]
        edges = [
            self._edge(engagement.id, "has_javascript", asset.id, javascript.id, provenance),
            self._edge(engagement.id, "has_version", javascript.id, version.id, provenance),
        ]
        for template in templates:
            endpoint_id = GraphNodeId(
                deterministic_id("dnoscanner.endpoint.v1", (str(engagement.id), template.origin.key, template.path))
            )
            operation_id = GraphNodeId(
                deterministic_id(
                    "dnoscanner.operation.v1",
                    (str(engagement.id), template.origin.key, template.path, template.method),
                )
            )
            target_asset_id = self._asset_id(engagement.id, template.origin)
            target_asset = self._node(
                engagement.id,
                GraphNodeId(target_asset_id),
                "asset",
                f"origin:{template.origin.key}",
                {"origin": template.origin.key, "in_scope": True},
                provenance,
            )
            endpoint = self._node(
                engagement.id,
                endpoint_id,
                "endpoint",
                f"endpoint:{template.origin.key}{template.path}",
                {"origin": template.origin.key, "path": template.path},
                provenance,
            )
            operation = self._node(
                engagement.id,
                operation_id,
                "operation",
                f"operation:{template.origin.key}{template.path}:{template.method}",
                {"origin": template.origin.key, "path": template.path, "method": template.method},
                provenance,
            )
            nodes.extend((target_asset, endpoint, operation))
            edges.extend(
                (
                    self._edge(engagement.id, "has_endpoint", target_asset.id, endpoint.id, provenance),
                    self._edge(engagement.id, "supports", endpoint.id, operation.id, provenance),
                    self._edge(engagement.id, "references", version.id, operation.id, provenance),
                )
            )
        return GraphDelta(nodes=tuple(nodes), edges=tuple(edges))

    async def _ensure_coverage(
        self,
        uow: UnitOfWork,
        workspace_id: WorkspaceId,
        template: RequestTemplate,
    ) -> None:
        asset_id = self._asset_id(template.engagement_id, template.origin)
        cell = WebCoverageCell(asset_id, template.path, template.method, template.source_role, "unassessed")
        existing = await uow.coverage.list(workspace_id, template.engagement_id)
        if any(record.cell == cell for record in existing):
            return
        await uow.coverage.add(
            workspace_id,
            CoverageRecord(
                CoverageId(
                    deterministic_id(
                        "dnoscanner.coverage.v1",
                        (str(template.engagement_id), str(template.id), template.source_role),
                    )
                ),
                template.engagement_id,
                cell,
                CoverageState.UNEXPLORED,
            ),
        )

    async def _find_duplicate(
        self,
        workspace_id: WorkspaceId,
        engagement_id: EngagementId,
        source_hash: Fingerprint,
        source_url: str,
        role: str,
    ) -> WebSurfaceResult | None:
        async with self._uow_factory() as uow:
            receipts = await uow.web_imports.list(workspace_id, engagement_id)
            await uow.commit()
        return next(
            (
                receipt.result
                for receipt in receipts
                if receipt.source_hash == source_hash and receipt.source_url == source_url and receipt.role == role
            ),
            None,
        )

    async def _engagement(self, workspace_id: WorkspaceId, engagement_id: EngagementId) -> Engagement:
        async with self._uow_factory() as uow:
            engagement = await uow.engagements.get(workspace_id, engagement_id)
            await uow.commit()
        if engagement is None:
            raise AggregateNotFound("engagement", engagement_id)
        return engagement

    @staticmethod
    def _asset_id(engagement_id: EngagementId, origin: Origin) -> AssetId:
        return AssetId(deterministic_id("dnoscanner.asset.v1", (str(engagement_id), origin.key)))

    @staticmethod
    def _node(
        engagement_id: EngagementId,
        node_id: GraphNodeId,
        kind: str,
        natural_key: str,
        attributes: dict[str, object],
        provenance: Provenance,
    ) -> GraphNode:
        node = GraphNode.create(engagement_id, kind, natural_key, attributes, provenance)
        return GraphNode(
            id=node_id,
            engagement_id=node.engagement_id,
            kind=node.kind,
            natural_key=node.natural_key,
            attributes=node.attributes,
            provenance=node.provenance,
        )

    @staticmethod
    def _edge(
        engagement_id: EngagementId,
        kind: str,
        from_node: GraphNodeId,
        to_node: GraphNodeId,
        provenance: Provenance,
    ) -> GraphEdge:
        edge = GraphEdge.create(engagement_id, kind, from_node, to_node, {}, provenance)
        return GraphEdge(
            id=GraphEdgeId(
                deterministic_id(
                    "dnoscanner.edge.v1",
                    (str(engagement_id), kind, str(from_node), str(to_node)),
                )
            ),
            engagement_id=edge.engagement_id,
            kind=edge.kind,
            from_node_id=edge.from_node_id,
            to_node_id=edge.to_node_id,
            attributes=edge.attributes,
            provenance=edge.provenance,
        )

    @staticmethod
    def _merge_analysis(first: JavaScriptAnalysis, second: JavaScriptAnalysis) -> JavaScriptAnalysis:
        operations = {
            (item.method, item.url, item.kind, item.operation_name): item
            for item in (*first.operations, *second.operations)
        }
        secrets = {item.fingerprint: item for item in (*first.secret_candidates, *second.secret_candidates)}
        return JavaScriptAnalysis(
            operations=tuple(operations.values()),
            routes=(*first.routes, *second.routes),
            feature_flags=(*first.feature_flags, *second.feature_flags),
            auth_flows=tuple(
                item
                for item in operations.values()
                if any(marker in item.url.lower() for marker in ("auth", "login", "logout", "refresh", "token"))
            ),
            trust_boundaries=tuple(sorted({*first.trust_boundaries, *second.trust_boundaries})),
            dom_sinks=(*first.dom_sinks, *second.dom_sinks),
            libraries=(*first.libraries, *second.libraries),
            secret_candidates=tuple(secrets.values()),
            parse_errors=tuple(sorted({*first.parse_errors, *second.parse_errors})),
        )
