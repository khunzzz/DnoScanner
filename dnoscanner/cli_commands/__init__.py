from __future__ import annotations

import click

from .actions import register as register_actions
from .analyst import register as register_analyst
from .backup import register as register_backup
from .browser import register as register_browser
from .domain import register as register_domain
from .evaluation import register as register_evaluation
from .execution import register as register_execution
from .extensions import register as register_extensions
from .findings import register as register_findings
from .freehand import register as register_freehand
from .knowledge import register as register_knowledge
from .lifecycle import register as register_lifecycle
from .manual import register as register_manual
from .oob import register as register_oob
from .outbox import register as register_outbox
from .planning import register as register_planning
from .providers import register as register_providers
from .registration import register as register_registration
from .sandbox import register as register_sandbox
from .source import register as register_source
from .tools import register as register_tools
from .traffic import register as register_traffic
from .web_traffic import register as register_web_traffic
from .worker import register as register_worker
from .workspaces import register as register_workspaces


def register_commands(cli: click.Group) -> None:
    register_evaluation(cli)
    register_execution(cli)
    register_providers(cli)
    register_traffic(cli)
    register_workspaces(cli)
    register_freehand(cli)
    register_planning(cli)
    register_web_traffic(cli)
    register_actions(cli)
    register_domain(cli)
    register_knowledge(cli)
    register_outbox(cli)
    register_findings(cli)
    register_analyst(cli)
    register_registration(cli)
    register_sandbox(cli)
    register_source(cli)
    register_browser(cli)
    register_worker(cli)
    register_lifecycle(cli)
    register_extensions(cli)
    register_tools(cli)
    register_oob(cli)
    register_manual(cli)
    register_backup(cli)
