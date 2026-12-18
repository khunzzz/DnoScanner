from __future__ import annotations

import ssl
import time
from collections.abc import Iterable
from urllib.parse import urlsplit

import httpcore
import httpx
from httpcore._backends.anyio import AnyIOBackend
from httpcore._backends.base import SOCKET_OPTION, AsyncNetworkStream

from dnoscanner.domain.engagement import Origin
from dnoscanner.ports.execution import ResolvedEndpoint
from dnoscanner.ports.http import HttpRequestData, HttpResponseData


class ResponseTooLarge(RuntimeError):
    pass


class _PinnedBackend(AnyIOBackend):
    def __init__(self, endpoint: ResolvedEndpoint) -> None:
        self._endpoint = endpoint

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[SOCKET_OPTION] | None = None,
    ) -> AsyncNetworkStream:
        return await super().connect_tcp(
            self._endpoint.ip,
            self._endpoint.port,
            timeout,
            local_address,
            socket_options,
        )


class _PoolTransport(httpx.AsyncBaseTransport):
    def __init__(self, pool: httpcore.AsyncConnectionPool, max_response_bytes: int) -> None:
        self._pool = pool
        self._max_response_bytes = max_response_bytes

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        body = await request.aread()
        core_request = httpcore.Request(
            method=request.method,
            url=str(request.url),
            headers=request.headers.raw,
            content=body,
            extensions=request.extensions,
        )
        response = await self._pool.handle_async_request(core_request)
        try:
            chunks = []
            size = 0
            async for chunk in response.aiter_stream():
                size += len(chunk)
                if size > self._max_response_bytes:
                    raise ResponseTooLarge(f"Response exceeds {self._max_response_bytes} bytes")
                chunks.append(chunk)
            content = b"".join(chunks)
            return httpx.Response(
                status_code=response.status,
                headers=response.headers,
                content=content,
                extensions=response.extensions,
                request=request,
            )
        finally:
            await response.aclose()

    async def aclose(self) -> None:
        await self._pool.aclose()


class HttpxTransport:
    def __init__(self, *, max_response_bytes: int = 262_144, verify: bool = True) -> None:
        self._max_response_bytes = max_response_bytes
        self._verify = verify

    async def send(
        self,
        request: HttpRequestData,
        endpoint: ResolvedEndpoint,
        *,
        timeout_seconds: float,
        max_response_bytes: int,
    ) -> HttpResponseData:
        parsed = urlsplit(request.url)
        if parsed.scheme not in {"http", "https"} or parsed.hostname is None:
            raise ValueError("HTTP transport requires an HTTP(S) URL")
        origin = Origin(
            parsed.scheme,
            parsed.hostname,
            parsed.port or (443 if parsed.scheme == "https" else 80),
        )
        headers = list(request.headers)
        if not any(name.lower() == "host" for name, _ in headers):
            default_port = 443 if origin.scheme == "https" else 80
            host = f"[{origin.host}]" if ":" in origin.host else origin.host
            headers.append(("Host", host if origin.port == default_port else f"{host}:{origin.port}"))
        ssl_context = ssl.create_default_context() if self._verify else ssl._create_unverified_context()
        pool = httpcore.AsyncConnectionPool(
            ssl_context=ssl_context,
            http1=True,
            http2=False,
            retries=0,
            network_backend=_PinnedBackend(endpoint),
            max_connections=1,
            max_keepalive_connections=0,
        )
        transport = _PoolTransport(pool, min(max_response_bytes, self._max_response_bytes))
        timeout = httpx.Timeout(timeout_seconds)
        started = time.monotonic()
        async with httpx.AsyncClient(
            transport=transport, timeout=timeout, follow_redirects=False, trust_env=False
        ) as client:
            response = await client.request(
                request.method,
                request.url,
                headers=headers,
                content=request.body,
                extensions={"sni_hostname": origin.host},
            )
        return HttpResponseData(
            status_code=response.status_code,
            reason=response.reason_phrase,
            http_version=response.http_version,
            headers=tuple(response.headers.multi_items()),
            body=response.content,
            duration_ms=int((time.monotonic() - started) * 1000),
        )
