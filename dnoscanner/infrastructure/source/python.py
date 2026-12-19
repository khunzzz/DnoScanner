from __future__ import annotations

import ast
import io
import stat
import zipfile

from dnoscanner.contracts.source import (
    CallFact,
    DataFlowFact,
    RouteFact,
    SourceAnalysis,
    SymbolFact,
    SymbolKind,
)

MAX_SOURCE_BYTES = 20_000_000


class PythonSourceAnalyzer:
    def analyze(self, payload: bytes) -> SourceAnalysis:
        return analyze_python_archive(payload)


def analyze_python_archive(payload: bytes) -> SourceAnalysis:
    routes: list[RouteFact] = []
    calls: list[CallFact] = []
    symbols: list[SymbolFact] = []
    dataflows: list[DataFlowFact] = []
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        infos = archive.infolist()
        if sum(item.file_size for item in infos) > MAX_SOURCE_BYTES:
            raise ValueError("Source archive exceeds analysis size limit")
        names = tuple(sorted(item.filename for item in infos))
        for info in infos:
            normalized = info.filename.replace("\\", "/")
            if normalized.startswith("/") or ".." in normalized.split("/") or stat.S_ISLNK(info.external_attr >> 16):
                raise ValueError("Source archive contains an unsafe path")
            if info.is_dir() or not info.filename.endswith(".py"):
                continue
            source = archive.read(info)
            if len(source) != info.file_size:
                raise ValueError("Source archive size mismatch")
            tree = ast.parse(source.decode("utf-8"), filename=info.filename)
            visitor = _Visitor(info.filename, routes, calls, symbols, dataflows)
            visitor.visit(tree)
    return SourceAnalysis(
        files=names,
        routes=tuple(sorted(set(routes), key=lambda item: (item.file, item.line, item.method, item.path))),
        calls=tuple(sorted(set(calls), key=lambda item: (item.file, item.line, item.caller, item.callee))),
        symbols=tuple(sorted(set(symbols), key=lambda item: (item.file, item.line, item.name))),
        dataflows=tuple(sorted(set(dataflows), key=lambda item: (item.file, item.line, item.variable, item.sink))),
    )


class _Visitor(ast.NodeVisitor):
    def __init__(
        self,
        file: str,
        routes: list[RouteFact],
        calls: list[CallFact],
        symbols: list[SymbolFact],
        dataflows: list[DataFlowFact],
    ) -> None:
        self.file = file
        self.routes = routes
        self.calls = calls
        self.symbols = symbols
        self.dataflows = dataflows
        self.functions: list[str] = []
        self.origins: list[dict[str, str]] = []

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._function(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self.symbols.append(SymbolFact(name=node.name, kind=SymbolKind.CLASS, file=self.file, line=node.lineno))
        self.generic_visit(node)

    def _function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self.symbols.append(SymbolFact(name=node.name, kind=SymbolKind.FUNCTION, file=self.file, line=node.lineno))
        for decorator in node.decorator_list:
            if not isinstance(decorator, ast.Call) or not decorator.args:
                continue
            method = _name(decorator.func).rsplit(".", 1)[-1].upper()
            if method not in {"GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"}:
                continue
            target = decorator.args[0]
            if isinstance(target, ast.Constant) and isinstance(target.value, str):
                self.routes.append(
                    RouteFact(method=method, path=target.value, handler=node.name, file=self.file, line=node.lineno)
                )
        self.functions.append(node.name)
        self.origins.append({})
        for statement in node.body:
            self.visit(statement)
        self.origins.pop()
        self.functions.pop()

    def visit_Assign(self, node: ast.Assign) -> None:
        if self.origins:
            origin = ast.unparse(node.value)
            for target in node.targets:
                if isinstance(target, ast.Name):
                    self.origins[-1][target.id] = origin
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        if self.functions:
            callee = _name(node.func)
            if callee:
                self.calls.append(CallFact(caller=self.functions[-1], callee=callee, file=self.file, line=node.lineno))
                if self.origins:
                    arguments = [*node.args, *(item.value for item in node.keywords)]
                    for argument in arguments:
                        if isinstance(argument, ast.Name) and argument.id in self.origins[-1]:
                            self.dataflows.append(
                                DataFlowFact(
                                    source=self.origins[-1][argument.id],
                                    sink=callee,
                                    variable=argument.id,
                                    file=self.file,
                                    line=node.lineno,
                                )
                            )
        self.generic_visit(node)

    def visit_Return(self, node: ast.Return) -> None:
        if self.origins and isinstance(node.value, ast.Name) and node.value.id in self.origins[-1]:
            self.dataflows.append(
                DataFlowFact(
                    source=self.origins[-1][node.value.id],
                    sink="return",
                    variable=node.value.id,
                    file=self.file,
                    line=node.lineno,
                )
            )
        self.generic_visit(node)


def _name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        parent = _name(node.value)
        return f"{parent}.{node.attr}" if parent else node.attr
    return ""
