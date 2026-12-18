from __future__ import annotations

import base64
import json

import pytest

from dnoscanner.infrastructure.web.javascript import TreeSitterJavaScriptAnalyzer
from dnoscanner.infrastructure.web.source_maps import JsonSourceMapParser, SourceMapError, inline_source_map


def test_ast_analysis_extracts_web_surface_without_llm() -> None:
    source = b"""
        import axios from "axios@1.7.2";
        const apiToken = "secret-value-123";
        fetch("/auth/refresh", {method: "POST"});
        axios.get("/orders");
        xhr.open("PUT", "/orders/1");
        const query = gql`mutation ApplyCoupon { applyCoupon }`;
        new WebSocket("wss://example.com/ws");
        new EventSource("/events");
        flags.newCheckout;
        element.innerHTML = value;
        window.postMessage(data, "*");
        const route = <Route path="/checkout" />;
    """

    result = TreeSitterJavaScriptAnalyzer().analyze(source)

    assert {(item.method, item.url) for item in result.operations} >= {
        ("POST", "/auth/refresh"),
        ("GET", "/orders"),
        ("PUT", "/orders/1"),
        ("POST", "/graphql"),
        ("GET", "wss://example.com/ws"),
        ("GET", "/events"),
    }
    assert result.operations[3].operation_name == "mutation:ApplyCoupon"
    assert result.auth_flows[0].url == "/auth/refresh"
    assert result.feature_flags[0].name == "newCheckout"
    assert result.routes[0].path == "/checkout"
    assert {item.kind for item in result.dom_sinks} == {"innerHTML"}
    assert result.trust_boundaries
    assert result.libraries[0].name == "axios" and result.libraries[0].version == "1.7.2"
    assert result.secret_candidates[0].name == "apiToken"
    assert result.secret_candidates[0].value.get_secret_value() == "secret-value-123"


def test_unicode_ast_offsets() -> None:
    source = 'const message = "привет"; fetch("/unicode");'.encode()

    result = TreeSitterJavaScriptAnalyzer().analyze(source)

    assert result.operations[0].url == "/unicode"


def test_source_map_reconstructs_sources_and_inline_data() -> None:
    source_map = json.dumps(
        {
            "version": 3,
            "sources": ["src/app.ts"],
            "sourcesContent": ["fetch('/hidden')"],
            "names": [],
            "mappings": "AAAA",
        }
    ).encode()
    encoded = base64.b64encode(source_map).decode()

    document = JsonSourceMapParser().parse(source_map)

    assert document.sources[0].content == "fetch('/hidden')"
    assert inline_source_map(f"//# sourceMappingURL=data:application/json;base64,{encoded}".encode()) == source_map


def test_source_map_rejects_mismatched_sources() -> None:
    with pytest.raises(SourceMapError):
        JsonSourceMapParser().parse(b'{"version":3,"sources":["a.js"],"sourcesContent":["a","b"],"mappings":""}')
