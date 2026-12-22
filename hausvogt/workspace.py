"""Client for the optional workspace Unix socket."""

import asyncio
import json
import os
import re
from pathlib import Path

from .connectors.base import Tool

STATE_DIR = Path(os.environ.get("WORKSPACE_STATE_DIR", "/var/lib/hausvogt-workspace"))
SOCKET_PATH = STATE_DIR / "workspace.sock"
FILE_BYTES = 32 * 1024
FILE_COUNT = 20
WEB_BYTES = 128 * 1024
FETCH_SECONDS = 12
REQUEST_LIMIT = FILE_BYTES * 6 + 4096
REPLY_LIMIT = WEB_BYTES * 6 + 4096
_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,79}")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]")


class WorkspaceError(ValueError):
    pass


def valid_name(name: str) -> bool:
    return isinstance(name, str) and _NAME.fullmatch(name) is not None


def text_bytes(content: str, limit: int = FILE_BYTES) -> bytes:
    if not isinstance(content, str) or _CONTROL.search(content):
        raise WorkspaceError("Only UTF-8 text files are supported.")
    try:
        data = content.encode("utf-8")
    except UnicodeError:
        raise WorkspaceError("Only UTF-8 text files are supported.") from None
    if len(data) > limit:
        raise WorkspaceError(f"Text exceeds the {limit}-byte limit.")
    return data


class WorkspaceClient:
    def __init__(self, path: Path | None = None):
        self.path = path if path is not None else SOCKET_PATH

    def available(self) -> bool:
        try:
            return self.path.is_socket()
        except OSError:
            return False

    async def _request(self, operation: str, **arguments):
        request = json.dumps({"operation": operation, "arguments": arguments}).encode() + b"\n"
        if len(request) > REQUEST_LIMIT:
            raise WorkspaceError("Workspace request too large.")
        try:
            async with asyncio.timeout(FETCH_SECONDS + 4):
                reader, writer = await asyncio.open_unix_connection(self.path, limit=REPLY_LIMIT)
                try:
                    writer.write(request)
                    await writer.drain()
                    reply = json.loads(await reader.readline())
                finally:
                    writer.close()
                    await writer.wait_closed()
            if not isinstance(reply, dict):
                raise ValueError
        except (OSError, TimeoutError, ValueError, RecursionError):
            raise WorkspaceError("The workspace service is unavailable.") from None
        if "result" not in reply:
            raise WorkspaceError("The workspace operation failed.")
        if reply.get("ok") is not True:
            raise WorkspaceError(str(reply["result"]))
        return reply["result"]

    async def list_files(self) -> list[str]:
        result = await self._request("list")
        if not isinstance(result, list) or len(result) > FILE_COUNT or not all(map(valid_name, result)):
            raise WorkspaceError("The workspace returned an invalid file list.")
        return result

    async def read_file(self, name: str) -> str:
        if not valid_name(name):
            raise WorkspaceError("Use a simple workspace filename.")
        content = await self._request("read", name=name)
        text_bytes(content)
        return content

    async def write_file(self, name: str, content: str) -> str:
        if not valid_name(name):
            raise WorkspaceError("Use a simple workspace filename.")
        text_bytes(content)
        return await self._request("write", name=name, content=content)

    async def fetch(self, url: str) -> str:
        return await self._request("fetch", url=url)

    def tools(self) -> list[Tool]:
        def tool(name, description, fn, *arguments, owner_write=False, outbound=False):
            async def run(**kwargs):
                try:
                    result = await fn(**kwargs)
                    if isinstance(result, list):
                        return "\n".join(result) or "The workspace is empty."
                    return result
                except WorkspaceError as error:
                    return str(error)

            return Tool(name, description, {"type": "object", "required": list(arguments),
                        "properties": {arg: {"type": "string"} for arg in arguments}}, run,
                        owner_write=owner_write, outbound=outbound)

        return [
            tool("workspace_list", "List filenames in the optional workspace.", self.list_files),
            tool("workspace_read", "Read UTF-8 text from a workspace file.", self.read_file, "name"),
            tool("workspace_write", "Create or replace a workspace text file at the owner's request. "
                 f"Use a simple filename and at most {FILE_BYTES} UTF-8 bytes.", self.write_file,
                 "name", "content", owner_write=True),
            tool("web_fetch", "Read text from an HTTPS URL on the workspace web allowlist.", self.fetch, "url",
                 # A URL can carry mail text out, so after a connector read the owner approves it.
                 outbound=True),
        ]
