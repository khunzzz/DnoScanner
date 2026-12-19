from __future__ import annotations

import asyncio
from pathlib import Path
from uuid import UUID, uuid4

import click
import yaml
from pydantic import TypeAdapter

from dnoscanner.application.knowledge import SourceResult
from dnoscanner.cli_support import _container, _emit, _ids, _state
from dnoscanner.domain.ids import (
    AssetId,
    DocumentId,
    EngagementId,
    KnowledgeSourceId,
    WorkspaceId,
)
from dnoscanner.domain.knowledge import KnowledgeSourceKind
from dnoscanner.domain.secrets import SecretRef


def register(cli: click.Group) -> None:
    @cli.group()
    def knowledge() -> None:
        pass

    @knowledge.group()
    def sources() -> None:
        pass

    @sources.command("add")
    @click.argument("path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
    @click.pass_context
    def knowledge_source_add(ctx: click.Context, path: Path) -> None:
        state = _state(ctx)
        if state.workspace is None:
            raise click.UsageError("--workspace is required")
        value = yaml.safe_load(path.read_text())
        if not isinstance(value, dict):
            raise click.ClickException("Knowledge source config must be an object")
        config = dict(value.get("config", {}))
        core = _container(state)
        vault = core.vault
        if vault is None:
            raise RuntimeError("Secret vault is unavailable")
        workspace_id = WorkspaceId(state.workspace)

        async def execute() -> SourceResult:
            if "dsn" in config:
                reference = await vault.create(EngagementId(workspace_id), str(config.pop("dsn")).encode())
                config["dsn_ref"] = TypeAdapter(SecretRef).dump_python(reference, mode="json")
            if "api_key" in config:
                reference = await vault.create(EngagementId(workspace_id), str(config.pop("api_key")).encode())
                config["api_key_ref"] = TypeAdapter(SecretRef).dump_python(reference, mode="json")
            return await core.knowledge.register_source(
                workspace_id,
                str(value["name"]),
                KnowledgeSourceKind(value["kind"]),
                config,
                actor="operator",
                correlation_id=uuid4(),
            )

        _emit(ctx, asyncio.run(execute()))

    @sources.command("doctor")
    @click.pass_context
    def knowledge_sources_doctor(ctx: click.Context) -> None:
        state = _state(ctx)
        if state.workspace is None:
            raise click.UsageError("--workspace is required")
        core = _container(state)
        result = asyncio.run(core.knowledge.doctor(WorkspaceId(state.workspace)))
        _emit(ctx, result)

    @knowledge.command("import")
    @click.argument("path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
    @click.option("--source", "source_id", type=UUID, required=True)
    @click.option("--title", required=True)
    @click.option("--url", required=True)
    @click.option("--namespace", default="public")
    @click.option("--document-type", default="report")
    @click.pass_context
    def knowledge_import(
        ctx: click.Context,
        path: Path,
        source_id: UUID,
        title: str,
        url: str,
        namespace: str,
        document_type: str,
    ) -> None:
        state = _state(ctx)
        if state.workspace is None:
            raise click.UsageError("--workspace is required")
        result = asyncio.run(
            _container(state).knowledge.import_document(
                WorkspaceId(state.workspace),
                KnowledgeSourceId(source_id),
                title,
                url,
                path.read_bytes(),
                namespace=namespace,
                document_type=document_type,
                actor="operator",
                correlation_id=uuid4(),
            )
        )
        _emit(ctx, result)

    @knowledge.command("search")
    @click.argument("query")
    @click.option("--source", "source_id", type=UUID)
    @click.option("--namespace", default="public")
    @click.option("--limit", type=click.IntRange(1, 50), default=10)
    @click.pass_context
    def knowledge_search(
        ctx: click.Context,
        query: str,
        source_id: UUID | None,
        namespace: str,
        limit: int,
    ) -> None:
        state = _state(ctx)
        if state.workspace is None:
            raise click.UsageError("--workspace is required")
        result = asyncio.run(
            _container(state).knowledge.search(
                WorkspaceId(state.workspace),
                query,
                source_id=KnowledgeSourceId(source_id) if source_id is not None else None,
                namespace=namespace,
                limit=limit,
            )
        )
        _emit(ctx, result)

    @knowledge.command("inspect")
    @click.argument("document_id", type=UUID)
    @click.pass_context
    def knowledge_inspect(ctx: click.Context, document_id: UUID) -> None:
        state = _state(ctx)
        if state.workspace is None:
            raise click.UsageError("--workspace is required")
        result = asyncio.run(_container(state).knowledge.inspect(WorkspaceId(state.workspace), DocumentId(document_id)))
        _emit(ctx, result)

    @knowledge.command("hypothesize")
    @click.argument("document_id", type=UUID)
    @click.option("--statement", required=True)
    @click.option("--asset", "assets", type=UUID, multiple=True, required=True)
    @click.option("--role", required=True)
    @click.option("--risk", required=True)
    @click.option("--action", required=True)
    @click.option("--experiment", required=True)
    @click.option("--success", required=True)
    @click.option("--falsify", required=True)
    @click.pass_context
    def knowledge_hypothesize(
        ctx: click.Context,
        document_id: UUID,
        statement: str,
        assets: tuple[UUID, ...],
        role: str,
        risk: str,
        action: str,
        experiment: str,
        success: str,
        falsify: str,
    ) -> None:
        state = _state(ctx)
        workspace_id, engagement_id = _ids(state)
        result = asyncio.run(
            _container(state).knowledge.create_hypothesis(
                workspace_id,
                engagement_id,
                DocumentId(document_id),
                statement=statement,
                asset_ids=tuple(AssetId(item) for item in assets),
                role=role,
                risk_area=risk,
                action_class=action,
                minimal_experiment=experiment,
                success_criteria=success,
                falsification_criteria=falsify,
                actor="operator",
                correlation_id=uuid4(),
            )
        )
        _emit(ctx, result)
