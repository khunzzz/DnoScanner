from __future__ import annotations

import ast
from pathlib import Path

PROJECT_ROOT = Path(__file__).parents[1]
DOMAIN_ROOT = PROJECT_ROOT / "dnoscanner" / "domain"
APPLICATION_ROOT = PROJECT_ROOT / "dnoscanner" / "application"


def test_domain_has_no_application_or_infrastructure_dependencies() -> None:
    violations: list[str] = []
    for path in DOMAIN_ROOT.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                if node.level > 1:
                    violations.append(f"{path.name}:{node.lineno}: relative import escapes domain")
                    continue
                modules = [node.module or ""]
            else:
                continue
            for module in modules:
                violations.extend(
                    f"{path.name}:{node.lineno}: {module}"
                    for module in modules
                    if module.startswith("dnoscanner") and not module.startswith("dnoscanner.domain")
                )

    assert not violations, "\n".join(violations)


def test_application_has_no_infrastructure_dependencies() -> None:
    forbidden = ("dnoscanner.infrastructure", "temporalio", "psycopg")
    violations: list[str] = []
    for path in APPLICATION_ROOT.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                modules = [node.module or ""]
            else:
                continue
            for module in modules:
                violations.extend(
                    f"{path.name}:{node.lineno}: {module}" for module in modules if module.startswith(forbidden)
                )

    assert not violations, "\n".join(violations)
