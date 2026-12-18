from __future__ import annotations

import ast
import re
from collections.abc import Iterator

from tree_sitter import Language, Node, Parser
from tree_sitter_javascript import language

from dnoscanner.contracts.web import (
    DomSinkFact,
    FeatureFlagFact,
    JavaScriptAnalysis,
    LibraryFact,
    OperationKind,
    RouteFact,
    SecretCandidate,
    WebOperation,
)
from dnoscanner.domain.common import Fingerprint

AUTH_MARKERS = ("auth", "login", "logout", "refresh", "sso", "token")
SECRET_MARKERS = ("apikey", "api_key", "secret", "token", "privatekey", "private_key", "password")
SECRET_PATTERNS = {
    "jwt": re.compile(r"^eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+$"),
    "aws_access_key": re.compile(r"^AKIA[0-9A-Z]{16}$"),
    "github_token": re.compile(r"^gh[pousr]_[A-Za-z0-9]{30,}$"),
}
GRAPHQL_OPERATION = re.compile(r"\b(query|mutation|subscription)\s+([A-Za-z_][A-Za-z0-9_]*)")


class TreeSitterJavaScriptAnalyzer:
    def __init__(self) -> None:
        self._parser = Parser(Language(language()))

    def analyze(self, payload: bytes) -> JavaScriptAnalysis:
        try:
            payload.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError("JavaScript source must be UTF-8") from exc
        source = payload
        tree = self._parser.parse(payload)
        operations: dict[tuple[object, ...], WebOperation] = {}
        routes: dict[tuple[str, int], RouteFact] = {}
        flags: dict[tuple[str, int], FeatureFlagFact] = {}
        sinks: dict[tuple[str, int], DomSinkFact] = {}
        libraries: dict[tuple[str, str | None], LibraryFact] = {}
        secrets: dict[tuple[str, str, int], SecretCandidate] = {}
        trust_boundaries: set[str] = set()
        errors: set[int] = set()

        def add_operation(
            method: str, url: str, kind: OperationKind, node: Node, operation_name: str | None = None
        ) -> None:
            if not _endpoint(url):
                return
            operation = WebOperation(
                method=method.upper(),
                url=url,
                kind=kind,
                line=_line(node),
                source="javascript_ast",
                operation_name=operation_name,
            )
            key = (operation.method, operation.url, operation.kind, operation.operation_name)
            operations[key] = operation

        for node in _walk(tree.root_node):
            if node.type == "ERROR" or node.is_missing:
                errors.add(_line(node))
            if node.type == "call_expression":
                function = node.child_by_field_name("function")
                arguments = node.child_by_field_name("arguments")
                if function is None:
                    continue
                name = _text(function, source)
                args = _arguments(arguments, source)
                if name == "fetch" and args:
                    method = _fetch_method(arguments, source)
                    add_operation(method, args[0], OperationKind.HTTP, node)
                if name.endswith(".open") and len(args) >= 2:
                    add_operation(args[0], args[1], OperationKind.HTTP, node)
                if (
                    name.startswith(("axios.", "api."))
                    and name.rsplit(".", 1)[-1].lower()
                    in {
                        "get",
                        "post",
                        "put",
                        "patch",
                        "delete",
                        "head",
                        "options",
                    }
                    and args
                ):
                    add_operation(name.rsplit(".", 1)[-1], args[0], OperationKind.HTTP, node)
                if name.rsplit(".", 1)[-1] in {"gql", "graphql"} and args:
                    for match in GRAPHQL_OPERATION.finditer(args[0]):
                        add_operation(
                            "POST",
                            "/graphql",
                            OperationKind.GRAPHQL,
                            node,
                            f"{match.group(1)}:{match.group(2)}",
                        )
                if name.endswith(".postMessage"):
                    trust_boundaries.add(f"postMessage:{_line(node)}")
                if name in {"eval", "Function", "document.write", "document.writeln"}:
                    sinks[(name, _line(node))] = DomSinkFact(kind=name, line=_line(node))
                if name.rsplit(".", 1)[-1] in {"isEnabled", "getFeatureFlag", "featureEnabled"} and args:
                    flags[(args[0], _line(node))] = FeatureFlagFact(name=args[0], line=_line(node))
                if name == "require" and args:
                    _add_library(libraries, args[0], node)
            elif node.type == "new_expression":
                constructor = node.child_by_field_name("constructor")
                args = _arguments(node.child_by_field_name("arguments"), source)
                if constructor is not None and args:
                    name = _text(constructor, source)
                    if name == "WebSocket":
                        add_operation("GET", args[0], OperationKind.WEBSOCKET, node)
                    elif name == "EventSource":
                        add_operation("GET", args[0], OperationKind.SSE, node)
            elif node.type == "jsx_attribute":
                name_node = node.named_children[0] if node.named_children else None
                value_node = node.named_children[1] if len(node.named_children) > 1 else None
                if name_node is None:
                    continue
                name = _text(name_node, source)
                value = _string(value_node, source) if value_node is not None else None
                if name == "path" and value:
                    routes[(value, _line(node))] = RouteFact(path=value, line=_line(node))
                if name == "dangerouslySetInnerHTML":
                    sinks[(name, _line(node))] = DomSinkFact(kind=name, line=_line(node))
            elif node.type == "assignment_expression":
                left = node.child_by_field_name("left")
                right = node.child_by_field_name("right")
                if left is not None and _text(left, source).rsplit(".", 1)[-1] in {
                    "innerHTML",
                    "outerHTML",
                    "srcdoc",
                }:
                    kind = _text(left, source).rsplit(".", 1)[-1]
                    sinks[(kind, _line(node))] = DomSinkFact(kind=kind, line=_line(node))
                if left is not None and right is not None:
                    _secret_assignment(_text(left, source), right, source, secrets)
            elif node.type == "variable_declarator":
                name_node = node.child_by_field_name("name")
                value_node = node.child_by_field_name("value")
                if name_node is not None and value_node is not None:
                    _secret_assignment(_text(name_node, source), value_node, source, secrets)
            elif node.type == "import_statement":
                module = next((_string(child, source) for child in node.named_children if child.type == "string"), None)
                if module:
                    _add_library(libraries, module, node)
            elif node.type == "member_expression":
                object_node = node.child_by_field_name("object")
                property_node = node.child_by_field_name("property")
                if object_node is not None and property_node is not None:
                    object_name = _text(object_node, source).rsplit(".", 1)[-1].lower()
                    if object_name in {"flags", "features", "featureflags"}:
                        name = _text(property_node, source)
                        flags[(name, _line(node))] = FeatureFlagFact(name=name, line=_line(node))
            if node.type in {"string", "template_string"}:
                value = _string(node, source)
                if value:
                    _secret_value("literal", value, node, secrets)

        operation_values = tuple(operations.values())
        return JavaScriptAnalysis(
            operations=operation_values,
            routes=tuple(routes.values()),
            feature_flags=tuple(flags.values()),
            auth_flows=tuple(
                operation
                for operation in operation_values
                if any(marker in operation.url.lower() for marker in AUTH_MARKERS)
            ),
            trust_boundaries=tuple(sorted(trust_boundaries)),
            dom_sinks=tuple(sinks.values()),
            libraries=tuple(libraries.values()),
            secret_candidates=tuple(secrets.values()),
            parse_errors=tuple(sorted(errors)),
        )


def _walk(node: Node) -> Iterator[Node]:
    yield node
    for child in node.children:
        yield from _walk(child)


def _text(node: Node, source: bytes) -> str:
    return source[node.start_byte : node.end_byte].decode("utf-8")


def _line(node: Node) -> int:
    return node.start_point[0] + 1


def _arguments(node: Node | None, source: bytes) -> list[str]:
    if node is None:
        return []
    values = []
    for child in node.named_children:
        value = _string(child, source)
        if value is not None:
            values.append(value)
    return values


def _string(node: Node | None, source: bytes) -> str | None:
    if node is None:
        return None
    text = _text(node, source)
    if node.type == "string":
        try:
            value = ast.literal_eval(text)
        except (ValueError, SyntaxError):
            return text[1:-1]
        return value if isinstance(value, str) else None
    if node.type == "template_string" and "${" not in text:
        return text[1:-1]
    if node.type == "string_fragment":
        return text
    return None


def _fetch_method(arguments: Node | None, source: bytes) -> str:
    if arguments is None:
        return "GET"
    for child in _walk(arguments):
        if child.type == "pair":
            key = child.child_by_field_name("key")
            value = child.child_by_field_name("value")
            if key is not None and _text(key, source).strip("'\"") == "method":
                return _string(value, source) or "GET"
    return "GET"


def _endpoint(value: str) -> bool:
    return (value.startswith("/") and not value.startswith("//")) or value.startswith(
        ("http://", "https://", "ws://", "wss://")
    )


def _add_library(libraries: dict[tuple[str, str | None], LibraryFact], module: str, node: Node) -> None:
    match = re.fullmatch(r"(@?[^@]+)@(\d+\.\d+\.\d+)", module)
    name, version = match.groups() if match else (module, None)
    libraries[(name, version)] = LibraryFact(name=name, version=version, line=_line(node))


def _secret_assignment(
    name: str, value_node: Node, source: bytes, secrets: dict[tuple[str, str, int], SecretCandidate]
) -> None:
    value = _string(value_node, source)
    normalized = name.lower().replace("-", "_")
    if value and any(marker in normalized for marker in SECRET_MARKERS):
        _secret_value(name, value, value_node, secrets)


def _secret_value(name: str, value: str, node: Node, secrets: dict[tuple[str, str, int], SecretCandidate]) -> None:
    if len(value) < 8 or value.startswith(("http://", "https://", "/")):
        return
    if not any(pattern.fullmatch(value) for pattern in SECRET_PATTERNS.values()) and name == "literal":
        return
    fingerprint = Fingerprint.for_bytes(value.encode("utf-8"))
    candidate = SecretCandidate(
        name=name,
        value=value,
        fingerprint=fingerprint,
        line=_line(node),
    )
    secrets[(name, fingerprint.value, _line(node))] = candidate
