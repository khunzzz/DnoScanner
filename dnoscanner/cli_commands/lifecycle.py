from __future__ import annotations

import asyncio
from uuid import uuid4

import click

from dnoscanner.cli_support import _container, _emit, _ids, _state
from dnoscanner.contracts.lifecycle import RetentionRule


def _rule(value: str) -> RetentionRule:
    role, separator, ttl = value.rpartition(":")
    if not separator or not role:
        raise click.BadParameter("Retention rule must use ROLE:SECONDS")
    try:
        seconds = int(ttl)
    except ValueError as exc:
        raise click.BadParameter("Retention TTL must be an integer") from exc
    try:
        return RetentionRule(artifact_role=role, retention_seconds=seconds)
    except ValueError as exc:
        raise click.BadParameter(str(exc)) from exc


def register(cli: click.Group) -> None:
    @cli.group()
    def retention() -> None:
        pass

    @retention.command("apply")
    @click.option("--rule", "rule_values", multiple=True, required=True, metavar="ROLE:SECONDS")
    @click.pass_context
    def apply(ctx: click.Context, rule_values: tuple[str, ...]) -> None:
        state = _state(ctx)
        workspace_id, engagement_id = _ids(state)
        rules = tuple(_rule(value) for value in rule_values)
        result = asyncio.run(
            _container(state).retention.apply(
                workspace_id,
                engagement_id,
                rules,
                actor="operator",
                correlation_id=uuid4(),
            )
        )
        _emit(ctx, result, summary=f"deleted={result.deleted} retained={result.retained} failed={result.failed}")
