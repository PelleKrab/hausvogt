import asyncio
import importlib.util
import logging
import os
import socket
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

spec = importlib.util.spec_from_file_location(
    "egress_proxy", Path(__file__).resolve().parents[1] / "egress-proxy.py"
)
proxy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(proxy)


async def exchange(request, payload=None, *, destinations=None):
    service = proxy.Proxy(destinations)
    server = await asyncio.start_server(service.handle, "127.0.0.1", 0, limit=proxy.HEADER_LIMIT)
    async with server, asyncio.timeout(5):
        reader, writer = await asyncio.open_connection("127.0.0.1", server.sockets[0].getsockname()[1])
        try:
            writer.write(request)
            await writer.drain()
            response = await reader.readuntil(b"\r\n\r\n")
            if payload is not None:
                writer.write(payload)
                await writer.drain()
                writer.write_eof()
            return response, await reader.read()
        finally:
            writer.close()
            await writer.wait_closed()


def request_for(authority, method="CONNECT"):
    return f"{method} {authority} HTTP/1.1\r\n\r\n".encode("ascii")


def test_main_routes_inherited_listeners_by_name(monkeypatch):
    monkeypatch.setenv("LISTEN_PID", str(os.getpid()))
    monkeypatch.setenv("LISTEN_FDS", "2")
    monkeypatch.setenv("LISTEN_FDNAMES", "workspace-proxy:egress-proxy")
    monkeypatch.setenv("EGRESS_EXTRA_HOSTS", "")
    monkeypatch.setenv("WORKSPACE_WEB_HOSTS", "workspace.example")
    monkeypatch.setattr(proxy, "socket", SimpleNamespace(socket=lambda *, fileno: fileno))
    primary, workspace = MagicMock(), MagicMock()
    primary.serve_forever = AsyncMock()
    start_server = AsyncMock(side_effect=[primary, workspace])
    monkeypatch.setattr(proxy.asyncio, "start_server", start_server)

    asyncio.run(proxy.main())

    main_call, workspace_call = start_server.await_args_list
    assert main_call.kwargs["sock"] == 4
    assert main_call.args[0].__self__.destinations == proxy.DESTINATIONS
    assert workspace_call.kwargs["sock"] == 3
    assert workspace_call.args[0].__self__.destinations == {b"workspace.example:443": "workspace.example"}
    primary.serve_forever.assert_awaited_once()


@pytest.mark.parametrize("host", [
    "calendar.proton.me", "login.microsoftonline.com", "graph.microsoft.com", "CALENDAR.PROTON.ME",
])
def test_allowed_host_tunnels_to_local_test_server(host, monkeypatch):
    async def echo(reader, writer):
        try:
            writer.write(await reader.read())
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async def run():
        upstream = await asyncio.start_server(echo, "127.0.0.1", 0)
        async with upstream:
            endpoint = upstream.sockets[0].getsockname()

            async def resolve(hostname, port, **kwargs):
                assert hostname == host.lower()
                assert port == 443
                return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", endpoint)]

            monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", resolve)
            # Permit the test's real TCP connection to its loopback echo server.
            monkeypatch.setattr(proxy, "is_public_address", lambda address: address == endpoint)
            response, body = await exchange(request_for(f"{host}:443"), b"test through tunnel")
            assert response.startswith(b"HTTP/1.1 200 ")
            assert body == b"test through tunnel"

    asyncio.run(run())


@pytest.mark.parametrize(
    ("method", "authority", "status"),
    [
        ("CONNECT", "example.com:443", 403),
        ("GET", "https://calendar.proton.me/", 405),
        ("CONNECT", "127.0.0.1:443", 403),
        ("CONNECT", "149.154.167.220:443", 403),
        ("CONNECT", "[::1]:443", 403),
        ("CONNECT", "calendar.proton.me:444", 403),
        ("CONNECT", "calendar.proton.me:0443", 403),
        ("CONNECT", "calendar.proton.me", 403),
        ("CONNECT", "calendar.proton.me.evil.com:443", 403),
        ("CONNECT", "calendar.proton.me@evil.com:443", 403),
        ("CONNECT", "calendar.proton.me.:443", 403),
        ("CONNECT", "calendar%2eproton.me:443", 403),
        ("CONNECT", "api.telegram.org:443", 403),  # Telegram was removed from the allowlist.
        ("CONNECT", "graph.microsoft.com.evil.com:443", 403),
        ("CONNECT", "login.microsoftonline.com:444", 403),
    ],
)
def test_rejected_request_never_connects(method, authority, status, monkeypatch, caplog):
    async def unexpected_connection(host):
        pytest.fail(f"Unexpected upstream connection to {host}")

    monkeypatch.setattr(proxy, "connect_upstream", unexpected_connection)
    response, body = asyncio.run(exchange(request_for(authority, method)))
    assert response.startswith(f"HTTP/1.1 {status} ".encode())
    assert body == b""
    assert f"Refused request ({status})" in caplog.text


@pytest.mark.parametrize(
    ("family", "address"),
    [
        (socket.AF_INET, ("127.0.0.1", 443)),
        (socket.AF_INET, ("10.0.0.1", 443)),
        (socket.AF_INET, ("169.254.169.254", 443)),
        (socket.AF_INET, ("224.0.0.1", 443)),
        (socket.AF_INET6, ("::ffff:127.0.0.1", 443, 0, 0)),
        (socket.AF_INET6, ("64:ff9b::7f00:1", 443, 0, 0)),
    ],
)
@pytest.mark.parametrize("workspace", [False, True])
def test_allowed_name_cannot_resolve_to_nonpublic_address(family, address, monkeypatch, caplog, workspace):
    async def resolve(host, port, **kwargs):
        return [(family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", address)]

    async def run():
        loop = asyncio.get_running_loop()
        sock_connect = loop.sock_connect

        async def check_dial(sock, target):
            assert target != address, "Attempted connection to non-public DNS answer"
            await sock_connect(sock, target)

        monkeypatch.setattr(loop, "getaddrinfo", resolve)
        monkeypatch.setattr(loop, "sock_connect", check_dial)
        destinations = proxy.host_destinations("calendar.proton.me", "WORKSPACE_WEB_HOSTS") if workspace else None
        response, _ = await exchange(request_for("calendar.proton.me:443"), destinations=destinations)
        assert response.startswith(b"HTTP/1.1 502 ")

    with caplog.at_level(logging.WARNING):
        asyncio.run(run())
    assert "Refused non-public DNS answer for calendar.proton.me" in caplog.text


def test_extra_hosts_are_validated_and_port_443_only(monkeypatch):
    monkeypatch.setattr(proxy, "DESTINATIONS", dict(proxy.DESTINATIONS))
    proxy.allow_hosts(" Outlook.Office365.com ,school.instructure.com,127.0.0.1,localhost,evil.com:22,*.x.org, ")
    assert proxy.DESTINATIONS[b"outlook.office365.com:443"] == "outlook.office365.com"
    assert proxy.DESTINATIONS[b"school.instructure.com:443"] == "school.instructure.com"
    assert len(proxy.DESTINATIONS) == 6
    response, _ = asyncio.run(exchange(request_for("outlook.office365.com:80")))
    assert response.startswith(b"HTTP/1.1 403")


def test_workspace_proxy_has_its_own_allowlist(monkeypatch):
    monkeypatch.setattr(proxy, "DESTINATIONS", dict(proxy.DESTINATIONS))
    proxy.allow_hosts("sidekick.example")
    workspace = proxy.host_destinations("docs.example,127.0.0.1,*.example", "WORKSPACE_WEB_HOSTS")
    assert workspace == {b"docs.example:443": "docs.example"}
    connected = []

    async def upstream(host, port):
        connected.append((host, port))
        raise OSError("test upstream")

    monkeypatch.setattr(proxy, "connect_upstream", upstream)

    async def run():
        for authority, destinations, status in (
            ("docs.example:443", None, 403),
            ("docs.example:443", {}, 403),
            ("docs.example:443", workspace, 502),
            ("docs.example:465", workspace, 403),
            ("sidekick.example:443", workspace, 403),
            ("calendar.proton.me:443", workspace, 403),
            ("smtp.gmail.com:465", workspace, 403),
        ):
            response, _ = await exchange(request_for(authority), destinations=destinations)
            assert response.startswith(f"HTTP/1.1 {status} ".encode())

    asyncio.run(run())
    assert connected == [("docs.example", 443)]
