"""
Local SOCKS5 proxy that every browser connection goes through.

Checking a hostname and then letting Chromium resolve it again leaves a gap: the
second lookup can return another address (DNS rebinding). Here the name is
resolved once, every address is checked, and the connection is opened to the
address that was checked. Chromium never does its own lookup.

It also sees what Playwright's `context.route` does not: HTTP redirects and
WebSocket connections.
"""

import asyncio
import ipaddress
import logging
import socket
import struct
from typing import Awaitable, Callable

from app.core.url_validator import ip_is_blocked

logger = logging.getLogger(__name__)

Resolver = Callable[[str, int], Awaitable[list[str]]]
Connector = Callable[[str, int], Awaitable[tuple[asyncio.StreamReader, asyncio.StreamWriter]]]

_HANDSHAKE_TIMEOUT = 10.0
_CONNECT_TIMEOUT = 10.0
_CHUNK = 64 * 1024

# SOCKS5 reply codes (RFC 1928)
_OK, _NOT_ALLOWED, _HOST_UNREACHABLE, _BAD_COMMAND, _BAD_ADDRESS = 0x00, 0x02, 0x04, 0x07, 0x08


async def resolve_host(host: str, port: int) -> list[str]:
    """Resolve a hostname to its addresses without blocking the event loop."""
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    return list(dict.fromkeys(info[4][0].split("%", 1)[0] for info in infos))


class _Refused(Exception):
    def __init__(self, code: int, reason: str):
        super().__init__(reason)
        self.code = code


class EgressProxy:
    """SOCKS5 server on loopback that only connects to public addresses."""

    def __init__(self, resolve: Resolver = resolve_host, connect: Connector = asyncio.open_connection):
        self._resolve = resolve
        self._connect = connect
        self._server: asyncio.Server | None = None
        self._tasks: set[asyncio.Task] = set()

    @property
    def url(self) -> str:
        if self._server is None:
            raise RuntimeError("EgressProxy is not running")
        return f"socks5://127.0.0.1:{self._server.sockets[0].getsockname()[1]}"

    async def start(self) -> None:
        if self._server is None:
            self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)

    async def close(self) -> None:
        if self._server is None:
            return
        self._server.close()
        self._server = None
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        self._tasks.add(task)
        upstream = None
        try:
            host, port = await asyncio.wait_for(self._handshake(reader, writer), _HANDSHAKE_TIMEOUT)
            up_reader, upstream = await self._open(host, port)
            await self._reply(writer, _OK)
            await asyncio.gather(self._pipe(reader, upstream), self._pipe(up_reader, writer))
        except _Refused as exc:
            logger.warning("Egress refused: %s", exc)
            await self._reply(writer, exc.code)
        except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError):
            pass
        finally:
            self._tasks.discard(task)
            for stream in (upstream, writer):
                if stream is not None:
                    stream.close()

    async def _handshake(self, reader, writer) -> tuple[str, int]:
        version, n_methods = await reader.readexactly(2)
        methods = await reader.readexactly(n_methods)
        if version != 5 or 0x00 not in methods:
            raise ConnectionError("not a SOCKS5 client")
        writer.write(b"\x05\x00")
        await writer.drain()

        _, command, _, kind = await reader.readexactly(4)
        if kind == 0x01:
            host = str(ipaddress.IPv4Address(await reader.readexactly(4)))
        elif kind == 0x04:
            host = str(ipaddress.IPv6Address(await reader.readexactly(16)))
        elif kind == 0x03:
            length = (await reader.readexactly(1))[0]
            host = (await reader.readexactly(length)).decode("ascii", "replace")
        else:
            raise _Refused(_BAD_ADDRESS, f"address type {kind}")
        (port,) = struct.unpack("!H", await reader.readexactly(2))
        if command != 0x01:  # CONNECT only: no BIND, no UDP
            raise _Refused(_BAD_COMMAND, f"command {command}")
        return host, port

    async def _open(self, host: str, port: int):
        """Resolve once, check every address, connect to a checked address."""
        try:
            addresses = await asyncio.wait_for(self._resolve(host, port), _CONNECT_TIMEOUT)
        except (OSError, UnicodeError, asyncio.TimeoutError):
            raise _Refused(_HOST_UNREACHABLE, f"{host!r} did not resolve") from None

        if not addresses or any(ip_is_blocked(address) for address in addresses):
            raise _Refused(_NOT_ALLOWED, f"{host!r} resolves to a blocked address")

        for address in addresses:
            try:
                return await asyncio.wait_for(self._connect(address, port), _CONNECT_TIMEOUT)
            except (OSError, asyncio.TimeoutError):
                continue
        raise _Refused(_HOST_UNREACHABLE, f"{host!r} did not accept a connection")

    @staticmethod
    async def _reply(writer: asyncio.StreamWriter, code: int) -> None:
        try:
            writer.write(bytes([5, code, 0, 1]) + b"\x00" * 6)
            await writer.drain()
        except OSError:
            pass

    @staticmethod
    async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while chunk := await reader.read(_CHUNK):
            writer.write(chunk)
            await writer.drain()
        if writer.can_write_eof():
            writer.write_eof()
