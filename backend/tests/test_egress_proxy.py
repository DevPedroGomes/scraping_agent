"""The egress proxy decides where the browser may connect.

The browser tests open a page on a "public" name and give it every way out we
know of: a redirect, a WebSocket, an iframe, a fetch and a name whose DNS
changes. A server on loopback plays the internal service and must see nothing.
"""

import asyncio
import os
import struct
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from playwright.async_api import async_playwright

from app.core.url_validator import ip_is_blocked
from app.services import route_guard
from app.services.egress_proxy import EgressProxy
from app.services.scraper_service import BrowserPool

PUBLIC = "93.184.216.34"


@pytest.mark.parametrize(
    "address",
    ["127.0.0.1", "10.0.0.5", "172.18.0.2", "169.254.169.254", "0.0.0.0", "224.0.0.1", "::", "::1",
     "::ffff:127.0.0.1", "::ffff:10.0.0.5", "fd00:ec2::254", "fe80::1", "64:ff9b::7f00:1", "not-an-ip"],
)
def test_blocked_addresses(address):
    assert ip_is_blocked(address)


@pytest.mark.parametrize("address", [PUBLIC, "1.1.1.1", "2606:4700:4700::1111", "::ffff:1.1.1.1"])
def test_public_addresses(address):
    assert not ip_is_blocked(address)


@asynccontextmanager
async def http_server(respond):
    """Tiny HTTP server. `respond(path)` returns the raw response; paths are recorded."""
    seen = []

    async def handle(reader, writer):
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            path = head.split(b" ")[1].decode()
            seen.append(path)
            writer.write(respond(path))
            await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            seen.append("raw connection")
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    try:
        yield server.sockets[0].getsockname()[1], seen
    finally:
        server.close()


def html(body: str) -> bytes:
    data = body.encode()
    head = f"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nConnection: close\r\nContent-Length: {len(data)}\r\n\r\n"
    return head.encode() + data


async def socks_connect(proxy: EgressProxy, host: str, port: int) -> int:
    """Ask the proxy for a connection and return its reply code."""
    proxy_port = int(proxy.url.rsplit(":", 1)[1])
    reader, writer = await asyncio.open_connection("127.0.0.1", proxy_port)
    try:
        writer.write(b"\x05\x01\x00")
        assert await reader.readexactly(2) == b"\x05\x00"
        name = host.encode()
        writer.write(b"\x05\x01\x00\x03" + bytes([len(name)]) + name + struct.pack("!H", port))
        return (await reader.readexactly(10))[1]
    finally:
        writer.close()


def test_connects_to_the_address_it_checked():
    async def run():
        lookups, connected = [], []

        async def resolve(host, port):
            lookups.append(host)
            return [PUBLIC] if len(lookups) == 1 else ["127.0.0.1"]

        async with http_server(lambda path: html("ok")) as (port, _):
            async def connect(address, _port):
                connected.append(address)
                return await asyncio.open_connection("127.0.0.1", port)

            proxy = EgressProxy(resolve, connect)
            await proxy.start()
            try:
                assert await socks_connect(proxy, "rebind.test", 80) == 0
                assert (lookups, connected) == (["rebind.test"], [PUBLIC])
                # the name now points inside: refused, with no connection attempt
                assert await socks_connect(proxy, "rebind.test", 80) == 2
                assert connected == [PUBLIC]
            finally:
                await proxy.close()

    asyncio.run(run())


def test_refuses_when_any_address_is_internal():
    async def run():
        async def resolve(host, port):
            return [PUBLIC, "10.0.0.5"]

        async def connect(address, port):
            raise AssertionError("must not connect")

        proxy = EgressProxy(resolve, connect)
        await proxy.start()
        try:
            assert await socks_connect(proxy, "mixed.test", 443) == 2
        finally:
            await proxy.close()

    asyncio.run(run())


def _browser_installed() -> bool:
    async def path():
        async with async_playwright() as p:
            return p.chromium.executable_path

    return Path(asyncio.run(path())).exists()


# CI sets REQUIRE_BROWSER so these cannot be skipped there unnoticed
needs_browser = pytest.mark.skipif(
    not os.getenv("REQUIRE_BROWSER") and not _browser_installed(),
    reason="Chromium is not installed (playwright install chromium)",
)


async def _visit(monkeypatch, path: str, stealth: bool) -> tuple[str, list[str], list[str]]:
    """Open http://public.test<path> in the pool. Returns (html or error, public hits, internal hits)."""
    async with http_server(lambda p: html("<h1>secret</h1>")) as (secret, internal_hits):
        target = f"127.0.0.1:{secret}"

        def respond(p):
            if p == "/redirect":
                return (f"HTTP/1.1 302 Found\r\nLocation: http://{target}/redirect\r\n"
                        "Connection: close\r\nContent-Length: 0\r\n\r\n").encode()
            return html(
                f"<h1>public page</h1><iframe src='http://{target}/iframe'></iframe><script>"
                f"new WebSocket('ws://{target}/ws'); new WebSocket('ws://rebind.test:{secret}/ws');"
                f"fetch('http://{target}/fetch',{{mode:'no-cors'}}).catch(()=>0);"
                f"fetch('http://rebind.test:{secret}/rebind',{{mode:'no-cors'}}).catch(()=>0);"
                "</script>"
            )

        async with http_server(respond) as (public, public_hits):
            # The route guard is told that every name is public, as if DNS
            # changed right after its check. Only the proxy sees the truth.
            async def guard_resolve(host, port):
                return [PUBLIC]

            async def proxy_resolve(host, port):
                return {"public.test": [PUBLIC], "rebind.test": ["127.0.0.1"]}.get(host, [host])

            async def connect(address, port):
                if address == PUBLIC:
                    return await asyncio.open_connection("127.0.0.1", public)
                return await asyncio.open_connection(address, port)

            monkeypatch.setattr(route_guard, "resolve_host", guard_resolve)
            pool = BrowserPool(egress=EgressProxy(proxy_resolve, connect))
            try:
                content = await pool.fetch_page(f"http://public.test{path}", stealth, {PUBLIC})
            except Exception as exc:
                content = f"error: {exc}"
            finally:
                await pool.close()
            return content, public_hits, internal_hits


@needs_browser
@pytest.mark.parametrize("stealth", [True, False])
def test_page_cannot_reach_an_internal_service(monkeypatch, stealth):
    content, public_hits, internal_hits = asyncio.run(_visit(monkeypatch, "/", stealth))
    assert "public page" in content
    assert public_hits == ["/"]
    assert internal_hits == []


@needs_browser
def test_redirect_to_an_internal_service_is_refused(monkeypatch):
    content, public_hits, internal_hits = asyncio.run(_visit(monkeypatch, "/redirect", True))
    assert public_hits == ["/redirect"]
    assert internal_hits == []
    assert "secret" not in content
