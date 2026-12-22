from __future__ import annotations

from typing import Any
from uuid import UUID

import click

from . import __version__
from .application.errors import ApplicationError
from .cli_commands import register_commands
from .cli_support import CliState
from .settings import get_settings
from .telemetry import configure_logging


class GreenblastGroup(click.Group):
    def invoke(self, ctx: click.Context) -> Any:
        try:
            return super().invoke(ctx)
        except click.exceptions.Exit:
            raise
        except (ApplicationError, ValueError, OSError, RuntimeError) as exc:
            raise click.ClickException(str(exc)) from exc


@click.group(cls=GreenblastGroup)
@click.version_option(__version__, prog_name="dnoscanner")
@click.option("--workspace", type=UUID, envvar="DNOSCANNER_WORKSPACE")
@click.option("--engagement", type=UUID, envvar="DNOSCANNER_ENGAGEMENT")
@click.option("--json", "json_output", is_flag=True)
@click.option("--log-level", type=click.Choice(["DEBUG", "INFO", "WARNING", "ERROR"], case_sensitive=False))
@click.pass_context
def cli(
    ctx: click.Context,
    workspace: UUID | None,
    engagement: UUID | None,
    json_output: bool,
    log_level: str | None,
) -> None:
    settings = get_settings()
    if log_level is not None:
        settings = settings.model_copy(
            update={"telemetry": settings.telemetry.model_copy(update={"log_level": log_level.upper()})}
        )
    configure_logging(settings.telemetry)
    ctx.obj = CliState(settings, workspace, engagement, json_output)


@cli.command()
def doctor() -> None:
    click.echo("DnoScanner runtime is ready")


register_commands(cli)


def main() -> None:
    cli()
