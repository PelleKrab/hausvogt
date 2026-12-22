import asyncio
import json
import os
import socket
from contextlib import asynccontextmanager

import httpx
import pytest

from hausvogt.config import Settings
from hausvogt.main import _main
from hausvogt.workspace import FILE_BYTES, FILE_COUNT, REQUEST_LIMIT, WEB_BYTES, WorkspaceClient, WorkspaceError
from hausvogt.workspace_service import WEB_PROXY, WorkspaceService


@asynccontextmanager
async def workspace_server(tmp_path, hosts=""):
    files = tmp_path / "files"
    files.mkdir(exist_ok=True)
    endpoint = tmp_path / "ws.sock"
    service = WorkspaceService(files, hosts)
    try:
        async with await asyncio.start_unix_server(service.handle, endpoint, limit=REQUEST_LIMIT):
            yield WorkspaceClient(endpoint), files
    finally:
        service.close()
        endpoint.unlink(missing_ok=True)


async def workspace_request(path, operation, **arguments):
    # Raw RPC verifies the server boundary even when callers bypass the Python client's checks.
    reader, writer = await asyncio.open_unix_connection(path)
    try:
        writer.write(json.dumps({"operation": operation, "arguments": arguments}).encode() + b"\n")
        await writer.drain()
        return json.loads(await reader.readline())
    finally:
        writer.close()
        await writer.wait_closed()


def test_workspace_file_operations_and_limits(tmp_path):
    async def run():
        secret = tmp_path / "secret.txt"
        secret.write_text("private")
        async with workspace_server(tmp_path) as (client, files):
            (files / "link.txt").symlink_to(secret)
            os.link(secret, files / "hard.txt")
            os.mkfifo(files / "pipe.txt")
            for name in ("../secret.txt", str(secret), "child/leaf.txt", "..\\secret.txt",
                         "link.txt", "hard.txt", "pipe.txt"):
                assert not (await workspace_request(client.path, "read", name=name))["ok"]
                assert not (await workspace_request(client.path, "write", name=name, content="changed"))["ok"]
            assert secret.read_text() == "private"
            assert await client.list_files() == []
            for name in ("link.txt", "hard.txt", "pipe.txt"):
                (files / name).unlink()
            for content in ("é" * (FILE_BYTES // 2 + 1), "binary\0data", "\ud800"):
                assert not (await workspace_request(client.path, "write", name="data.txt", content=content))["ok"]
            (files / "bad.txt").write_bytes(b"\xff")
            assert not (await workspace_request(client.path, "read", name="bad.txt"))["ok"]
            (files / "bad.txt").write_bytes(b"x" * (FILE_BYTES + 1))
            assert not (await workspace_request(client.path, "read", name="bad.txt"))["ok"]
            (files / "bad.txt").unlink()
            exact = "é" * (FILE_BYTES // 2)
            await client.write_file("report.txt", exact)
            assert await client.read_file("report.txt") == exact
            slots = asyncio.Semaphore(4)

            async def write(i):
                async with slots:
                    return await workspace_request(client.path, "write", name=f"file{i}.txt", content="ok")

            writes = await asyncio.gather(*(write(i) for i in range(FILE_COUNT)))
            assert sum(reply["ok"] for reply in writes) == FILE_COUNT - 1
            assert len(await client.list_files()) == FILE_COUNT
            await client.write_file("report.txt", "updated")
            assert await client.read_file("report.txt") == "updated"
            assert (files / "report.txt").stat().st_mode & 0o777 == 0o600

    asyncio.run(run())


@pytest.fixture
def workspace_http(monkeypatch):
    requests, responses = [], {}
    http_client = httpx.AsyncClient

    def upstream(request):
        requests.append(str(request.url))
        status, headers, body = responses[str(request.url)]
        return httpx.Response(status, headers=headers, stream=httpx.ByteStream(body))

    def proxied_client(**options):
        assert options.pop("proxy") == WEB_PROXY
        assert options["trust_env"] is False
        assert options["follow_redirects"] is False
        return http_client(transport=httpx.MockTransport(upstream), **options)

    monkeypatch.setattr("hausvogt.workspace_service.AsyncClient", proxied_client)
    return requests, responses


def test_workspace_web_checks_each_redirect_and_sanitizes_html(tmp_path, workspace_http):
    requests, responses = workspace_http
    start = "https://docs.example/start"
    final = "https://other.example/page"
    responses[final] = (200, {"content-type": "text/html; charset=utf-8"},
                        b"<p>Visible text</p><script>hidden script</script><p hidden>hidden prompt</p>")

    async def run():
        async with workspace_server(tmp_path, " docs.example, OTHER.example,127.0.0.1,*.local ") as (client, _):
            for url in ("http://docs.example/start", "https://docs.example:444/", "https://user@docs.example/",
                        "https://docs.example.evil.test/", "https://127.0.0.1/", "https://[::1]/"):
                with pytest.raises(WorkspaceError, match="allowlist"):
                    await client.fetch(url)
            assert requests == []
            for location in ("https://evil.test/", "//127.0.0.1/", "https://[::1]/", "http://other.example/"):
                requests.clear()
                responses[start] = (302, {"location": location}, b"")
                with pytest.raises(WorkspaceError, match="allowlist"):
                    await client.fetch(start)
                assert requests == [start]
            requests.clear()
            responses[start] = (302, {"location": final}, b"")
            assert (await client.fetch(start)).strip() == "Visible text"
            assert requests == [start, final]
            responses[start] = (302, {"location": "/start"}, b"")
            with pytest.raises(WorkspaceError, match="redirects"):
                await client.fetch(start)

    asyncio.run(run())


def test_workspace_web_disabled_and_response_limits(tmp_path, workspace_http):
    requests, responses = workspace_http
    url = "https://docs.example/"

    async def run():
        async with workspace_server(tmp_path) as (client, _):
            with pytest.raises(WorkspaceError, match="disabled"):
                await client.fetch(url)
            assert requests == []
        async with workspace_server(tmp_path, "docs.example") as (client, _):
            for headers, body, error in (
                ({"content-type": "image/png"}, b"PNG", "plain text and HTML"),
                ({"content-type": "text/plain", "content-encoding": "gzip"}, b"gzip", "uncompressed"),
                ({"content-type": "text/plain"}, b"x" * (WEB_BYTES + 1), "exceeds"),
            ):
                responses[url] = (200, headers, body)
                with pytest.raises(WorkspaceError, match=error):
                    await client.fetch(url)
            responses[url] = (200, {"content-type": "text/plain"}, b"private reading")
            assert await client.fetch(url) == "private reading"

    asyncio.run(run())


def test_service_routes_calendar_through_proxy(tmp_path, monkeypatch, capsys):
    proxy_requests = []
    ollama_requests = []
    resolve = socket.getaddrinfo

    def loopback_only(host, *args, **kwargs):
        assert host in ('127.0.0.1', b'127.0.0.1'), f'Unexpected direct lookup for {host}'
        return resolve(host, *args, **kwargs)

    monkeypatch.setattr(socket, 'getaddrinfo', loopback_only)
    for name in ('http_proxy', 'https_proxy', 'all_proxy', 'no_proxy', 'ALL_PROXY'):
        monkeypatch.delenv(name, raising=False)

    async def respond(reader, writer, requests, status, body=b''):
        try:
            headers = await reader.readuntil(b'\r\n\r\n')
            requests.append(headers.split(b'\r\n', 1)[0])
            writer.write(b'HTTP/1.1 ' + status + b'\r\nContent-Length: '
                         + str(len(body)).encode() + b'\r\nConnection: close\r\n\r\n' + body)
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async def proxy_handler(reader, writer):
        await respond(reader, writer, proxy_requests, b'403 Forbidden')

    async def ollama_handler(reader, writer):
        await respond(reader, writer, ollama_requests, b'200 OK', b'{"models":[{"name":"test:latest"}]}')

    async def run():
        async with await asyncio.start_server(proxy_handler, '127.0.0.1', 0) as proxy:
            async with await asyncio.start_server(ollama_handler, '127.0.0.1', 0) as ollama:
                proxy_url = f'http://127.0.0.1:{proxy.sockets[0].getsockname()[1]}'
                monkeypatch.setenv('HTTPS_PROXY', proxy_url)
                monkeypatch.setenv('HTTP_PROXY', proxy_url)
                monkeypatch.setenv('NO_PROXY', 'localhost,127.0.0.1,::1')
                settings = Settings(
                    ollama_url=f'http://127.0.0.1:{ollama.sockets[0].getsockname()[1]}',
                    model='test',
                    calendar_ics_urls=('https://calendar.proton.me/test.ics',), data_dir=tmp_path,
                )
                await _main('doctor', settings)

    asyncio.run(run())
    assert proxy_requests == [b'CONNECT calendar.proton.me:443 HTTP/1.1']
    assert ollama_requests == [b'GET /api/tags HTTP/1.1']
    assert 'Ollama: reachable; test pulled' in capsys.readouterr().out
