#!/usr/bin/env python3
"""Loopback HTTP CONNECT proxy for Hausvogt's HTTPS upstreams."""

import asyncio
import ipaddress
import logging
import os
import re
import socket
from concurrent.futures import ThreadPoolExecutor

DESTINATIONS = {
    b"calendar.proton.me:443": "calendar.proton.me",
    b"login.microsoftonline.com:443": "login.microsoftonline.com",
    b"graph.microsoft.com:443": "graph.microsoft.com",
    # Implicit-TLS SMTP for calendar invites from Hausvogt's own mailbox to the owner.
    b"smtp.gmail.com:465": "smtp.gmail.com",
}
HEADER_LIMIT = 8192
HEADER_TIMEOUT = 5
CONNECT_TIMEOUT = 10
TUNNEL_TIMEOUT = 180
CONNECTION_LIMIT = 32
IPV6_GLOBAL_UNICAST = ipaddress.IPv6Network("2000::/3")
IPV6_6TO4 = ipaddress.IPv6Network("2002::/16")
HOSTNAME = re.compile(r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")

log = logging.getLogger("hausvogt.egress")


def is_public_address(address):
    ip = ipaddress.ip_address(address[0])
    if not ip.is_global or ip.is_multicast:
        return False
    if ip.version == 6:
        return address[3] == 0 and ip in IPV6_GLOBAL_UNICAST and ip not in IPV6_6TO4
    return True


def host_destinations(value, setting):
    """Parse comma-separated hostnames (HTTPS port 443 only) from root-owned config."""
    hosts = {}
    for name in (part.strip().lower() for part in value.split(",")):
        if not name:
            continue
        if HOSTNAME.fullmatch(name):
            hosts[f"{name}:443".encode("ascii")] = name
        else:
            log.warning("Ignoring invalid %s entry", setting)
    return hosts


def allow_hosts(value):
    DESTINATIONS.update(host_destinations(value, "EGRESS_EXTRA_HOSTS"))


async def connect_upstream(host, port=443):
    loop = asyncio.get_running_loop()
    async with asyncio.timeout(CONNECT_TIMEOUT):
        answers = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        for family, kind, protocol, _, address in answers:
            if not is_public_address(address):
                log.warning("Refused non-public DNS answer for %s", host)
                continue
            dial = socket.socket(family, kind, protocol)
            try:
                dial.setblocking(False)
                # Connect to the checked address, with no second hostname lookup.
                await loop.sock_connect(dial, address)
                reader, writer = await asyncio.open_connection(sock=dial)
            except OSError:
                dial.close()
                continue
            except BaseException:
                dial.close()
                raise
            return reader, writer
    raise OSError("No reachable public address")


async def reply(writer, status, reason):
    headers = b""
    if status != 200:
        headers = b"Content-Length: 0\r\nConnection: close\r\n"
    if status == 405:
        headers += b"Allow: CONNECT\r\n"
    writer.write(f"HTTP/1.1 {status} {reason}\r\n".encode("ascii") + headers + b"\r\n")
    await writer.drain()


async def reject(writer, status, reason, detail):
    # Request targets may contain credentials or control characters.
    log.warning("Refused request (%d): %s", status, detail)
    await reply(writer, status, reason)


async def pump(source, destination):
    while True:
        async with asyncio.timeout(TUNNEL_TIMEOUT):
            data = await source.read(65536)
            if not data:
                destination.write_eof()
                return
            destination.write(data)
            await destination.drain()


async def close_writer(writer):
    writer.close()
    try:
        await asyncio.wait_for(writer.wait_closed(), timeout=1)
    except (OSError, TimeoutError):
        writer.transport.abort()


class Proxy:
    def __init__(self, destinations=None):
        self.active = 0
        self.destinations = DESTINATIONS if destinations is None else destinations

    async def handle(self, reader, writer):
        try:
            if self.active >= CONNECTION_LIMIT:
                await reject(writer, 503, "Service Unavailable", "connection limit")
                return
            self.active += 1
            try:
                await self.handle_request(reader, writer)
            finally:
                self.active -= 1
        except OSError:
            log.info("Client connection closed")
        finally:
            await close_writer(writer)

    async def handle_request(self, reader, writer):
        try:
            header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), HEADER_TIMEOUT)
        except (TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            await reject(writer, 400, "Bad Request", "incomplete or oversized headers")
            return

        fields = header.split(b"\r\n", 1)[0].split(b" ")
        if len(fields) != 3 or fields[2] not in (b"HTTP/1.0", b"HTTP/1.1"):
            await reject(writer, 400, "Bad Request", "invalid request line")
            return
        method, authority, _ = fields
        if method != b"CONNECT":
            await reject(writer, 405, "Method Not Allowed", "method other than CONNECT")
            return
        host = self.destinations.get(authority.lower())
        if host is None:
            await reject(writer, 403, "Forbidden", "authority outside allowlist")
            return

        try:
            port = int(authority.rsplit(b":", 1)[1])
            upstream_reader, upstream_writer = await connect_upstream(host, port)
        except (OSError, TimeoutError) as error:
            log.warning("Upstream connection failed for %s (%s)", host, type(error).__name__)
            await reply(writer, 502, "Bad Gateway")
            return

        try:
            await reply(writer, 200, "Connection Established")
            log.info("Opened tunnel to %s:%d", host, port)
            try:
                async with asyncio.TaskGroup() as tunnel:
                    tunnel.create_task(pump(reader, upstream_writer))
                    tunnel.create_task(pump(upstream_reader, writer))
            except* (OSError, TimeoutError):
                log.info("Tunnel closed for %s", host)
        finally:
            await close_writer(upstream_writer)


async def main():
    names = os.environ.get("LISTEN_FDNAMES", "").split(":")
    if (os.environ.get("LISTEN_PID") != str(os.getpid()) or os.environ.get("LISTEN_FDS") != str(len(names))
            or len(names) != len(set(names)) or set(names) not in ({"egress-proxy"}, {"egress-proxy", "workspace-proxy"})):
        raise RuntimeError("Expected the systemd egress proxy listener and optional workspace listener")
    listeners = {name: fd for fd, name in enumerate(names, start=3)}

    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=4))
    allow_hosts(os.environ.get("EGRESS_EXTRA_HOSTS", ""))
    log.info("Allowed hosts: %s", ", ".join(sorted(DESTINATIONS.values())))
    proxy = Proxy()
    server = await asyncio.start_server(proxy.handle, sock=socket.socket(fileno=listeners["egress-proxy"]),
                                        limit=HEADER_LIMIT)
    async with server:
        log.info("Egress proxy listener active")
        if "workspace-proxy" not in listeners:
            await server.serve_forever()
            return
        hosts = host_destinations(os.environ.get("WORKSPACE_WEB_HOSTS", ""), "WORKSPACE_WEB_HOSTS")
        workspace = Proxy(hosts)
        workspace_server = await asyncio.start_server(workspace.handle,
                                                      sock=socket.socket(fileno=listeners["workspace-proxy"]),
                                                      limit=HEADER_LIMIT)
        async with workspace_server:
            log.info("Workspace proxy listener active")
            await server.serve_forever()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    asyncio.run(main())
