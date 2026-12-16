"""Serve bounded text files and HTTPS reads over the systemd workspace socket."""

import asyncio
import json
import os
import re
import socket
import stat
from contextlib import suppress
from pathlib import Path
from urllib.parse import urljoin, urlsplit

from httpx import AsyncClient, HTTPError, InvalidURL, Response

from .connectors.email import _html_to_text
from .workspace import (
    FETCH_SECONDS, FILE_BYTES, FILE_COUNT, REQUEST_LIMIT, STATE_DIR, WEB_BYTES,
    WorkspaceError, text_bytes, valid_name,
)

WEB_PROXY = "http://127.0.0.1:18766"
_HOST = re.compile(r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")
_URL_FORBIDDEN = re.compile(r"[\x00-\x20\x7f\\]")
_TEMP = ".write"
_REDIRECTS = {301, 302, 303, 307, 308}
_MAX_REDIRECTS = 3


def _regular_file(status: os.stat_result) -> bool:
    return stat.S_ISREG(status.st_mode) and status.st_nlink == 1


class WorkspaceService:
    def __init__(self, files: Path, web_hosts: str):
        self.directory = os.open(files, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        self.web_hosts = {name for part in web_hosts.split(",") if _HOST.fullmatch(name := part.strip().lower())}
        self.active = 0

    def close(self):
        os.close(self.directory)

    def list_files(self) -> list[str]:
        names = []
        for name in sorted(os.listdir(self.directory)):
            if valid_name(name):
                status = os.stat(name, dir_fd=self.directory, follow_symlinks=False)
                if _regular_file(status) and status.st_size <= FILE_BYTES:
                    names.append(name)
        return names[:FILE_COUNT]

    def read_file(self, name: str) -> str:
        if not valid_name(name):
            raise WorkspaceError("Use a simple workspace filename.")
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.directory)
        with os.fdopen(fd, "rb") as file:
            if not _regular_file(os.fstat(file.fileno())):
                raise WorkspaceError("Only regular workspace files are supported.")
            data = file.read(FILE_BYTES + 1)
        if len(data) > FILE_BYTES:
            raise WorkspaceError(f"Text exceeds the {FILE_BYTES}-byte limit.")
        try:
            content = data.decode("utf-8")
        except UnicodeError:
            raise WorkspaceError("Only UTF-8 text files are supported.") from None
        text_bytes(content)
        return content

    def write_file(self, name: str, content: str) -> str:
        if not valid_name(name):
            raise WorkspaceError("Use a simple workspace filename.")
        data = text_bytes(content)
        try:
            status = os.stat(name, dir_fd=self.directory, follow_symlinks=False)
        except FileNotFoundError:
            if len(set(os.listdir(self.directory)) - {_TEMP}) >= FILE_COUNT:
                raise WorkspaceError(f"The workspace holds at most {FILE_COUNT} files.") from None
        else:
            if not _regular_file(status):
                raise WorkspaceError("Only regular workspace files are supported.")

        # These operations run without yielding on the server's event loop. The fixed scratch
        # name bounds leftover storage even if the process exits during a write.
        with suppress(FileNotFoundError):
            os.unlink(_TEMP, dir_fd=self.directory)
        fd = os.open(_TEMP, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=self.directory)
        try:
            with os.fdopen(fd, "wb") as file:
                file.write(data)
                file.flush()
                os.fsync(file.fileno())
            os.replace(_TEMP, name, src_dir_fd=self.directory, dst_dir_fd=self.directory)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(_TEMP, dir_fd=self.directory)
        return f"Saved {name}."

    def _check_url(self, url: str):
        if not isinstance(url, str) or len(url) > 4096 or _URL_FORBIDDEN.search(url):
            raise WorkspaceError("Use a valid HTTPS URL on the workspace allowlist.")
        try:
            target = urlsplit(url)
            if (target.scheme == "https" and target.hostname in self.web_hosts and target.username is None
                    and target.port in (None, 443)):
                return
        except ValueError:
            pass
        raise WorkspaceError("Use a valid HTTPS URL on the workspace allowlist.")

    async def fetch(self, url: str) -> str:
        if not self.web_hosts:
            raise WorkspaceError("Workspace web fetching is disabled.")
        self._check_url(url)
        try:
            async with asyncio.timeout(FETCH_SECONDS), AsyncClient(
                proxy=WEB_PROXY, trust_env=False, follow_redirects=False,
                headers={"Accept": "text/plain, text/html", "Accept-Encoding": "identity"},
            ) as client:
                for hop in range(_MAX_REDIRECTS + 1):
                    self._check_url(url)
                    client.cookies.clear()
                    async with client.stream("GET", url) as response:
                        if response.status_code not in _REDIRECTS:
                            response.raise_for_status()
                            return await self._response_text(response)
                        location = response.headers.get("location", "")
                        if not location or _URL_FORBIDDEN.search(location) or hop == _MAX_REDIRECTS:
                            raise WorkspaceError("Invalid or excessive web redirects.")
                        url = urljoin(url, location)
        except (HTTPError, InvalidURL, TimeoutError):
            raise WorkspaceError("The workspace could not fetch this URL.") from None

    async def _response_text(self, response: Response) -> str:
        media_type = response.headers.get("content-type", "").partition(";")[0].strip().lower()
        if media_type not in {"text/plain", "text/html"} or response.headers.get(
            "content-encoding", "identity"
        ).lower() != "identity":
            raise WorkspaceError("The workspace accepts only uncompressed plain text and HTML.")
        body = bytearray()
        async for chunk in response.aiter_raw(chunk_size=8192):
            if len(body) + len(chunk) > WEB_BYTES:
                raise WorkspaceError(f"Web response exceeds the {WEB_BYTES}-byte limit.")
            body.extend(chunk)
        text = body.decode(response.encoding or "utf-8", errors="replace")
        if media_type == "text/html":
            text = _html_to_text(text)
        text_bytes(text, WEB_BYTES)
        return text

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            if self.active >= 8:
                return
            self.active += 1
            try:
                await self._handle_request(reader, writer)
            finally:
                self.active -= 1
        except (OSError, TimeoutError):
            pass
        finally:
            writer.close()
            with suppress(OSError, TimeoutError):
                await asyncio.wait_for(writer.wait_closed(), timeout=1)

    async def _handle_request(self, reader, writer):
        try:
            data = await asyncio.wait_for(reader.readline(), timeout=2)
            request = json.loads(data)
            arguments = request["arguments"]
            match request["operation"]:
                case "list":
                    result = self.list_files(**arguments)
                case "read":
                    result = self.read_file(**arguments)
                case "write":
                    result = self.write_file(**arguments)
                case "fetch":
                    result = await self.fetch(**arguments)
                case _:
                    raise WorkspaceError("Unknown workspace operation.")
        except WorkspaceError as error:
            reply = {"ok": False, "result": str(error)}
        except (OSError, KeyError, TypeError, ValueError, LookupError, RecursionError):
            reply = {"ok": False, "result": "Invalid or unavailable workspace request."}
        else:
            reply = {"ok": True, "result": result}
        writer.write(json.dumps(reply).encode() + b"\n")
        await asyncio.wait_for(writer.drain(), timeout=2)


async def main():
    if os.environ.get("LISTEN_PID") != str(os.getpid()) or os.environ.get("LISTEN_FDS") != "1":
        raise RuntimeError("Start the workspace through its systemd socket.")
    service = WorkspaceService(STATE_DIR / "files", os.environ.get("WORKSPACE_WEB_HOSTS", ""))
    try:
        # systemd owns the socket path and keeps listening across service restarts.
        async with await asyncio.start_server(service.handle, sock=socket.socket(fileno=3),
                                              limit=REQUEST_LIMIT) as server:
            await server.serve_forever()
    finally:
        service.close()


if __name__ == "__main__":
    asyncio.run(main())
