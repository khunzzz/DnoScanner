from __future__ import annotations

import ssl
import time
from collections.abc import Iterable
from typing import Any, cast
from urllib.parse import urlsplit

import anyio
import httpcore
import httpx
from anyio.abc import SocketAttribute
from anyio.streams.tls import TLSAttribute, TLSStream

from dnoscanner.contracts.traffic import ConnectionKind, EndpointEvidence
from dnoscanner.domain.engagement import Origin
from dnoscanner.ports.execution import ResolvedEndpoint
from dnoscanner.ports.http import HttpConnectionMetadata, HttpRequestData, HttpResponseData


class ResponseTooLarge(RuntimeError):
    pass


class _AnyIOStream(httpcore.AsyncNetworkStream):
    def __init__(self, stream: Any) -> None:
        self._stream = stream

    async def read(
        self,
        max_bytes: int,
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> bytes:
        try:
            if timeout is None:
                return cast(bytes, await self._stream.receive(max_bytes))
            with anyio.fail_after(timeout):
                return cast(bytes, await self._stream.receive(max_bytes))
        except anyio.EndOfStream:
            return b""

    async def write(
        self,
        buffer: bytes,
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> None:
        if timeout is None:
            await self._stream.send(buffer)
            return
        with anyio.fail_after(timeout):
            await self._stream.send(buffer)

    async def aclose(self) -> None:
        await self._stream.aclose()

    async def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,  # noqa: ASYNC109
    ) -> httpcore.AsyncNetworkStream:
        if timeout is None:
            stream = await TLSStream.wrap(
                self._stream,
                hostname=server_hostname,
                ssl_context=ssl_context,
                standard_compatible=False,
                server_side=False,
            )
        else:
            with anyio.fail_after(timeout):
                stream = await TLSStream.wrap(
                    self._stream,
                    hostname=server_hostname,
                    ssl_context=ssl_context,
                    standard_compatible=False,
                    server_side=False,
                )
        return _AnyIOStream(stream)

    def get_extra_info(self, info: str) -> Any:
        if info == "socket":
            return self._stream.extra(SocketAttribute.raw_socket)  # noqa: S610
        if info == "ssl_object" and isinstance(self._stream, TLSStream):
            return self._stream.extra(TLSAttribute.ssl_object)  # noqa: S610
        return None


class _PinnedBackend(httpcore.AsyncNetworkBackend):
    def __init__(self, endpoint: ResolvedEndpoint) -> None:
        self._endpoint = endpoint

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,  # noqa: ASYNC109
        local_address: str | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        del host, port
        if timeout is None:
            stream = await anyio.connect_tcp(self._endpoint.ip, self._endpoint.port, local_host=local_address)
        else:
            with anyio.fail_after(timeout):
                stream = await anyio.connect_tcp(self._endpoint.ip, self._endpoint.port, local_host=local_address)
        if socket_options:
            raw_socket = stream.extra(SocketAttribute.raw_socket)  # noqa: S610
            for option in socket_options:
                if len(option) != 3:
                    raise ValueError("Unsupported socket option shape")
                raw_socket.setsockopt(*option)
        return _AnyIOStream(stream)

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,  # noqa: ASYNC109
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        del socket_options
        if timeout is None:
            return _AnyIOStream(await anyio.connect_unix(path))
        with anyio.fail_after(timeout):
            return _AnyIOStream(await anyio.connect_unix(path))

    async def sleep(self, seconds: float) -> None:
        await anyio.sleep(seconds)


class _PoolTransport(httpx.AsyncBaseTransport):
    def __init__(
        self,
        pool: httpcore.AsyncConnectionPool | httpcore.AsyncHTTPProxy,
        max_response_bytes: int,
    ) -> None:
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
    def __init__(
        self,
        *,
        max_response_bytes: int = 262_144,
        verify: bool = True,
        proxy_url: str | None = None,
    ) -> None:
        self._max_response_bytes = max_response_bytes
        self._verify = verify
        self._proxy_url = self._validate_proxy(proxy_url)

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
        if self._verify:
            ssl_context = ssl.create_default_context()
        else:
            ssl_context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ssl_context.check_hostname = False
            ssl_context.verify_mode = ssl.CERT_NONE
        pool: httpcore.AsyncConnectionPool | httpcore.AsyncHTTPProxy
        if self._proxy_url is None:
            pool = httpcore.AsyncConnectionPool(
                ssl_context=ssl_context,
                http1=True,
                http2=True,
                retries=0,
                network_backend=_PinnedBackend(endpoint),
                max_connections=1,
                max_keepalive_connections=0,
            )
        else:
            pool = httpcore.AsyncHTTPProxy(
                self._proxy_url,
                ssl_context=ssl_context,
                http1=True,
                http2=True,
                retries=0,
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
            connection=self._connection(endpoint),
        )

    def _connection(self, endpoint: ResolvedEndpoint) -> HttpConnectionMetadata:
        if self._proxy_url is None:
            return HttpConnectionMetadata(
                connected=EndpointEvidence(host=endpoint.ip, port=endpoint.port, family=endpoint.family),
                kind=ConnectionKind.DIRECT,
            )
        parsed = urlsplit(self._proxy_url)
        if parsed.hostname is None:
            raise ValueError("Caido proxy hostname is missing")
        return HttpConnectionMetadata(
            connected=EndpointEvidence(host=parsed.hostname, port=parsed.port or 80),
            kind=ConnectionKind.PROXY,
            transformations=("caido",),
        )

    @staticmethod
    def _validate_proxy(proxy_url: str | None) -> str | None:
        if proxy_url is None:
            return None
        parsed = urlsplit(proxy_url)
        if parsed.scheme != "http" or not parsed.hostname:
            raise ValueError("Caido proxy must use an HTTP URL")
        if parsed.username or parsed.password or parsed.query or parsed.fragment or parsed.path not in {"", "/"}:
            raise ValueError("Caido proxy URL cannot contain credentials, path, query, or fragment")
        return proxy_url.rstrip("/")
