from __future__ import annotations

import asyncio
from uuid import UUID

import dns.message
import dns.rcode
from dns.exception import DNSException

from dnoscanner.application.errors import AggregateNotFound
from dnoscanner.application.oob import OOBService
from dnoscanner.domain.errors import InvalidTransition
from dnoscanner.domain.ids import OOBInteractionId, WorkspaceId

MAX_DNS_MESSAGE_BYTES = 4096


class DNSCallbackServer(asyncio.DatagramProtocol):
    def __init__(self, service: OOBService, domain: str, host: str = "127.0.0.1", port: int = 0) -> None:
        self._service = service
        self._domain = domain.lower().rstrip(".")
        self._host = host
        self._port = port
        self._transport: asyncio.DatagramTransport | None = None
        self._tasks: set[asyncio.Task[None]] = set()

    @property
    def port(self) -> int:
        if self._transport is None:
            raise RuntimeError("DNS callback server is not running")
        return int(self._transport.get_extra_info("sockname")[1])

    async def start(self) -> None:
        if self._transport is not None:
            raise RuntimeError("DNS callback server is already running")
        loop = asyncio.get_running_loop()
        transport, _ = await loop.create_datagram_endpoint(lambda: self, local_addr=(self._host, self._port))
        self._transport = transport

    async def stop(self) -> None:
        if self._transport is not None:
            self._transport.close()
            self._transport = None
        if self._tasks:
            await asyncio.gather(*tuple(self._tasks))

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        if not isinstance(transport, asyncio.DatagramTransport):
            raise TypeError("DNS callback requires a datagram transport")

    def datagram_received(self, data: bytes, address: tuple[str, int]) -> None:
        if not data or len(data) > MAX_DNS_MESSAGE_BYTES or self._transport is None:
            return
        task = asyncio.create_task(self._respond(data, address))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _respond(self, payload: bytes, address: tuple[str, int]) -> None:
        response = await _record_dns(self._service, self._domain, payload, address)
        if response is not None and self._transport is not None:
            self._transport.sendto(response, address)


async def _record_dns(
    service: OOBService,
    domain: str,
    payload: bytes,
    address: tuple[str, int],
) -> bytes | None:
    try:
        message = dns.message.from_wire(payload)
        response = dns.message.make_response(message)
        labels = message.question[0].name.to_text().lower().rstrip(".").split(".")
        suffix = domain.split(".")
        if len(labels) != len(suffix) + 2 or labels[2:] != suffix:
            response.set_rcode(dns.rcode.NXDOMAIN)
            return response.to_wire()
        workspace_id = WorkspaceId(UUID(labels[0]))
        interaction_id = OOBInteractionId(UUID(labels[1]))
        await service.record(
            workspace_id,
            interaction_id,
            payload,
            source=address[0],
            actor="oob-dns-receiver",
            correlation_id=interaction_id,
        )
        return response.to_wire()
    except (DNSException, ValueError, AggregateNotFound, InvalidTransition):
        try:
            response.set_rcode(dns.rcode.NXDOMAIN)
            return response.to_wire()
        except (DNSException, UnboundLocalError):
            return None
    except Exception:
        try:
            response.set_rcode(dns.rcode.SERVFAIL)
            return response.to_wire()
        except (DNSException, UnboundLocalError):
            return None
