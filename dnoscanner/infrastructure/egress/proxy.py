from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import signal
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from dnoscanner_egress import ScopeDenied, origin, origin_key, resolve, sanitized_path  # type: ignore[import-not-found]

MAX_HEADERS = 32_768


class Proxy:
    def __init__(self, config: dict[str, Any], audit_path: Path) -> None:
        self.config = config
        self.audit_path = audit_path
        self.lock = asyncio.Lock()
        self.available_at = 0.0
        self.requests = 0

    async def client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        started = time.monotonic()
        method = "UNKNOWN"
        target_origin = ""
        path = "/"
        address = None
        allowed = False
        status = None
        reason = ""
        observed = False
        try:
            raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=30)
            observed = True
            if len(raw) > MAX_HEADERS:
                raise ValueError("Headers too large")
            lines = raw[:-4].decode("iso-8859-1").split("\r\n")
            method, target, _ = lines[0].split(" ", 2)
            headers = [line.split(":", 1) for line in lines[1:] if ":" in line]
            if method == "CONNECT":
                target_origin = origin_key(origin(target, "https"))
                path = "/"
            else:
                parsed = urlsplit(target)
                if not parsed.scheme:
                    host = next((value.strip() for name, value in headers if name.lower() == "host"), "")
                    target = f"http://{host}{target}"
                    parsed = urlsplit(target)
                target_origin = origin_key(origin(target, "http"))
                path = sanitized_path(target)
            resolved = await asyncio.to_thread(
                resolve, self.config, origin(target_origin, "https" if method == "CONNECT" else "http")
            )
            address = resolved[0]
            await self.acquire()
            allowed = True
            upstream_reader, upstream_writer = await asyncio.wait_for(
                asyncio.open_connection(resolved[0], resolved[1]), timeout=30
            )
            if method == "CONNECT":
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await writer.drain()
                status = 200
                await self.tunnel(reader, writer, upstream_reader, upstream_writer)
            else:
                status = await self.forward(
                    raw, lines, headers, target, reader, writer, upstream_reader, upstream_writer
                )
        except ScopeDenied as exc:
            reason = str(exc)
            status = 403
            await self.respond(writer, 403, "Scope denied")
        except Exception as exc:
            reason = type(exc).__name__
            status = 502
            await self.respond(writer, 502, "Egress request failed")
        finally:
            if observed:
                self.record(
                    action_id=self.config["action_id"],
                    method=method,
                    origin=target_origin,
                    path=path,
                    resolved_ip=address,
                    allowed=allowed,
                    status_code=status,
                    duration_ms=int((time.monotonic() - started) * 1000),
                    reason=reason,
                )
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()

    async def acquire(self) -> None:
        async with self.lock:
            if self.requests >= self.config["max_requests"]:
                raise ScopeDenied("Task network request limit exceeded")
            self.requests += 1
            now = time.monotonic()
            start = max(now, self.available_at)
            self.available_at = start + 1 / self.config["requests_per_second"]
        delay = max(0.0, start - time.monotonic())
        if delay:
            await asyncio.sleep(delay)

    async def forward(
        self,
        raw: bytes,
        lines: list[str],
        headers: list[list[str]],
        target: str,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
        upstream_reader: asyncio.StreamReader,
        upstream_writer: asyncio.StreamWriter,
    ) -> int | None:
        if any(name.lower() == "transfer-encoding" for name, _ in headers):
            raise ValueError("Chunked request bodies are unsupported")
        parsed = urlsplit(target)
        origin_path = urlunsplit(("", "", parsed.path or "/", parsed.query, ""))
        method, _, version = lines[0].split(" ", 2)
        output = [f"{method} {origin_path} {version}\r\n".encode("iso-8859-1")]
        for name, value in headers:
            if name.lower() not in {"proxy-connection", "proxy-authorization", "connection", "host"}:
                output.append(f"{name}: {value}\r\n".encode("iso-8859-1"))
        output.append(f"Host: {parsed.netloc}\r\n".encode("iso-8859-1"))
        output.append(b"Connection: close\r\n\r\n")
        upstream_writer.write(b"".join(output))
        await upstream_writer.drain()
        content_length = next(
            (int(value.strip()) for name, value in headers if name.lower() == "content-length"),
            0,
        )
        if content_length:
            upstream_writer.write(await client_reader.readexactly(content_length))
            await upstream_writer.drain()
        response = await asyncio.wait_for(upstream_reader.readuntil(b"\r\n\r\n"), timeout=60)
        status = int(response.split(b" ", 2)[1])
        client_writer.write(response)
        await client_writer.drain()
        while chunk := await upstream_reader.read(65_536):
            client_writer.write(chunk)
            await client_writer.drain()
        upstream_writer.close()
        await upstream_writer.wait_closed()
        return status

    async def tunnel(
        self,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
        upstream_reader: asyncio.StreamReader,
        upstream_writer: asyncio.StreamWriter,
    ) -> None:
        async def relay(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            while chunk := await reader.read(65_536):
                writer.write(chunk)
                await writer.drain()
            writer.close()

        await asyncio.gather(
            relay(client_reader, upstream_writer),
            relay(upstream_reader, client_writer),
        )

    async def respond(self, writer: asyncio.StreamWriter, status: int, message: str) -> None:
        if writer.is_closing():
            return
        payload = message.encode()
        writer.write(
            f"HTTP/1.1 {status} {message}\r\nContent-Length: {len(payload)}\r\nConnection: close\r\n\r\n".encode()
            + payload
        )
        with contextlib.suppress(OSError):
            await writer.drain()

    def record(self, **values: object) -> None:
        with self.audit_path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(values, sort_keys=True, separators=(",", ":")) + "\n")


async def main(config_path: Path, audit_path: Path) -> None:
    config = json.loads(await asyncio.to_thread(config_path.read_text))
    proxy = Proxy(config, audit_path)
    server = await asyncio.start_server(proxy.client, "0.0.0.0", 3128)  # noqa: S104
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, server.close)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--audit", type=Path, required=True)
    args = parser.parse_args()
    asyncio.run(main(args.config, args.audit))
