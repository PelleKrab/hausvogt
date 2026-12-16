"""MCP (Model Context Protocol) client connector for stdio servers."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import threading
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.exceptions import MCPError
from mcp.types import CONNECTION_CLOSED

from ..llm import MAX_TOOL_RESULT_BYTES, clip, is_invisible
from .base import Connector, Item, Tool, format_email_address, write_private_atomic
from .email import clean_body, trim_reply

if TYPE_CHECKING:
    from ..config import Settings

log = logging.getLogger(__name__)

CALL_TIMEOUT_SECONDS = 30.0
MAX_DESCRIPTION_CHARS = 300
MAX_TOOL_NAME_CHARS = 64
MAX_MAIL_RESULT_BYTES = 1_000_000
_MAX_SEEN_IDS = 10_000
_HTML_MARKUP = re.compile(r"<(?:html|body|div|p|span|table|br|!doctype|script|style)(?=[\s/>]|$)", re.I)
_MAIL_OPERATIONS = frozenset({
    "list_unread",
    "read",
    "mark_read",
    "move",
    "list_folders",
})
_MAX_SCHEMA_DEPTH = 4
_ALLOWED_SCHEMA_TYPES = frozenset({"string", "integer", "number", "boolean", "array", "object", "null"})
_SUPPORTED_SCHEMA_KEYS = frozenset({
    "type",
    "description",
    "enum",
    "items",
    "properties",
    "required",
    "minimum",
    "maximum",
    "minLength",
    "maxLength",
    "default",
    "additionalProperties",
})


@dataclass(frozen=True)
class _MailOpConfig:
    tool: str
    args: dict[str, Any] = field(default_factory=dict)
    id_arg: str = "id"
    folder_arg: str = "folder"
    low_folder: str | None = None


@dataclass(frozen=True)
class _MailConfig:
    list_unread: _MailOpConfig
    read: _MailOpConfig | None = None
    mark_read: _MailOpConfig | None = None
    move: _MailOpConfig | None = None
    list_folders: _MailOpConfig | None = None


@dataclass(frozen=True)
class _ServerConfig:
    name: str
    command: str
    args: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict, repr=False)
    tools: frozenset[str] | None = None
    read_only_tools: frozenset[str] = field(default_factory=frozenset)
    mail: _MailConfig | None = None


@dataclass
class _ServerState:
    config: _ServerConfig
    task: asyncio.Task[None] | None = None
    session: ClientSession | None = None
    stop_event: asyncio.Event | None = None
    lock: asyncio.Lock | None = None
    last_error: str | None = None
    tool_count: int = 0


def _strip_untrusted(text: str, *, allow_newlines: bool = False) -> str:
    chars: list[str] = []
    for ch in text:
        if allow_newlines and ch in "\n\t":
            chars.append(ch)
            continue
        if is_invisible(ch) or unicodedata.category(ch).startswith("C"):
            if not allow_newlines and ch in "\r\n\t":
                chars.append(" ")
            continue
        chars.append(ch)
    return "".join(chars)


def _sanitize_description(raw: Any) -> str:
    cleaned = " ".join(_strip_untrusted(str(raw or ""), allow_newlines=False).split())
    if len(cleaned) <= MAX_DESCRIPTION_CHARS:
        return cleaned
    return cleaned[: MAX_DESCRIPTION_CHARS - 3] + "..."


def _sanitize_tool_name(server: str, tool: str, used: set[str]) -> str:
    s = re.sub(r"[^a-z0-9_]", "_", server.lower()).strip("_") or "server"
    t = re.sub(r"[^a-z0-9_]", "_", tool.lower()).strip("_") or "tool"
    base = f"mcp_{s}_{t}"[:MAX_TOOL_NAME_CHARS]
    candidate = base
    counter = 2
    while candidate in used:
        suffix = f"_{counter}"
        candidate = base[: MAX_TOOL_NAME_CHARS - len(suffix)] + suffix
        counter += 1
    used.add(candidate)
    return candidate


def _sanitize_primitive(value: Any) -> str | int | float | bool | None:
    if isinstance(value, str):
        return _strip_untrusted(value, allow_newlines=False)[:200]
    if isinstance(value, (bool, int, float)) or value is None:
        return value
    return None


def _sanitize_schema(raw: Any, *, depth: int = 0) -> dict[str, Any]:
    if not isinstance(raw, dict) or depth > _MAX_SCHEMA_DEPTH:
        return {"type": "object", "properties": {}} if depth == 0 else {}
    out: dict[str, Any] = {}
    for key in _SUPPORTED_SCHEMA_KEYS:
        if key not in raw:
            continue
        val = raw[key]
        if key == "type":
            if isinstance(val, str) and val in _ALLOWED_SCHEMA_TYPES:
                out[key] = val
        elif key == "description":
            desc = _sanitize_description(val)
            if desc:
                out[key] = desc
        elif key == "enum" and isinstance(val, list):
            items = [_sanitize_primitive(v) for v in val[:50]]
            out[key] = [item for item in items if item is not None or None in val]
        elif key == "items" and isinstance(val, dict):
            out[key] = _sanitize_schema(val, depth=depth + 1)
        elif key == "properties" and isinstance(val, dict):
            props: dict[str, Any] = {}
            for prop_name, prop_schema in val.items():
                if not isinstance(prop_name, str) or not isinstance(prop_schema, dict):
                    continue
                clean_prop = _strip_untrusted(prop_name, allow_newlines=False).strip()
                if clean_prop:
                    props[clean_prop] = _sanitize_schema(prop_schema, depth=depth + 1)
            out[key] = props
        elif key == "required" and isinstance(val, list):
            out[key] = [
                _strip_untrusted(item, allow_newlines=False).strip()
                for item in val
                if isinstance(item, str)
            ]
        elif key in {"minimum", "maximum", "minLength", "maxLength"}:
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                out[key] = val
        elif key == "default":
            prim = _sanitize_primitive(val)
            if prim is not None or val is None:
                out[key] = prim
        elif key == "additionalProperties":
            if isinstance(val, bool):
                out[key] = val
            elif isinstance(val, dict):
                out[key] = _sanitize_schema(val, depth=depth + 1)
    if depth == 0:
        out["type"] = "object"
        props = out.get("properties")
        if not isinstance(props, dict):
            props = {}
            out["properties"] = props
        if "required" in out:
            out["required"] = [name for name in out["required"] if name in props]
            if not out["required"]:
                del out["required"]
    return out


def _build_child_env(server_env: dict[str, str]) -> dict[str, str]:
    """Pass only PATH, HOME, and the server's configured env — never the agent's own secrets."""
    env: dict[str, str] = {}
    for key in ("PATH", "HOME"):
        val = os.environ.get(key)
        if val is not None:
            env[key] = val
    env.update(server_env)
    return env


def _parse_mail_op(server_name: str, op_name: str, raw: Any) -> _MailOpConfig:
    if not isinstance(raw, dict):
        raise ValueError(f"MCP server {server_name!r} mail.{op_name} must be an object")
    tool = raw.get("tool")
    if not isinstance(tool, str) or not tool.strip():
        raise ValueError(f"MCP server {server_name!r} mail.{op_name}.tool must be a non-empty string")
    raw_args = raw.get("args", {})
    if not isinstance(raw_args, dict):
        raise ValueError(f"MCP server {server_name!r} mail.{op_name}.args must be an object")

    def _opt_str(key: str, default: str | None) -> str | None:
        if key not in raw or raw[key] is None:
            return default
        val = raw[key]
        if not isinstance(val, str) or not val.strip():
            raise ValueError(f"MCP server {server_name!r} mail.{op_name}.{key} must be a non-empty string")
        return val.strip()

    return _MailOpConfig(
        tool=tool.strip(),
        args=dict(raw_args),
        id_arg=_opt_str("id_arg", "id") or "id",
        folder_arg=_opt_str("folder_arg", "folder") or "folder",
        low_folder=_opt_str("low_folder", None),
    )


def _parse_mail_config(server_name: str, raw: Any) -> _MailConfig:
    if not isinstance(raw, dict):
        raise ValueError(f"MCP server {server_name!r} 'mail' must be an object")
    unknown = set(raw) - _MAIL_OPERATIONS
    if unknown:
        raise ValueError(f"MCP server {server_name!r} 'mail' has unknown operation(s): {sorted(unknown)}")
    if "list_unread" not in raw:
        raise ValueError(f"MCP server {server_name!r} 'mail' requires 'list_unread'")
    parsed = {op: _parse_mail_op(server_name, op, raw[op]) for op in raw}
    return _MailConfig(
        list_unread=parsed["list_unread"],
        read=parsed.get("read"),
        mark_read=parsed.get("mark_read"),
        move=parsed.get("move"),
        list_folders=parsed.get("list_folders"),
    )


def _load_mcp_config(path: Path) -> dict[str, _ServerConfig]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("mcpServers"), dict):
        raise ValueError("MCP_CONFIG must be a JSON object with an 'mcpServers' object")
    servers: dict[str, _ServerConfig] = {}
    for name, cfg in data["mcpServers"].items():
        if not isinstance(name, str) or not name.strip() or not isinstance(cfg, dict):
            raise ValueError(f"Invalid MCP server entry: {name!r}")
        command = cfg.get("command")
        if not isinstance(command, str) or not command.strip():
            raise ValueError(f"MCP server {name!r} requires a stdio 'command'")
        raw_args = cfg.get("args", [])
        if not isinstance(raw_args, list) or not all(isinstance(a, str) for a in raw_args):
            raise ValueError(f"MCP server {name!r} 'args' must be a list of strings")
        raw_env = cfg.get("env", {})
        if not isinstance(raw_env, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in raw_env.items()
        ):
            raise ValueError(f"MCP server {name!r} 'env' must be a string-to-string object")
        raw_tools = cfg.get("tools")
        if raw_tools is not None:
            if not isinstance(raw_tools, list) or not all(isinstance(t, str) for t in raw_tools):
                raise ValueError(f"MCP server {name!r} 'tools' must be a list of strings")
            tools_allow: frozenset[str] | None = frozenset(raw_tools)
        else:
            tools_allow = None
        raw_ro = cfg.get("read_only_tools", [])
        if not isinstance(raw_ro, list) or not all(isinstance(t, str) for t in raw_ro):
            raise ValueError(f"MCP server {name!r} 'read_only_tools' must be a list of strings")
        raw_mail = cfg.get("mail")
        mail_cfg = _parse_mail_config(name, raw_mail) if raw_mail is not None else None
        servers[name] = _ServerConfig(
            name=name,
            command=command,
            args=tuple(raw_args),
            env=dict(raw_env),
            tools=tools_allow,
            read_only_tools=frozenset(raw_ro),
            mail=mail_cfg,
        )
    return servers


def _extract_text_result(result: Any, *, max_bytes: int = MAX_TOOL_RESULT_BYTES) -> str:
    parts: list[str] = []
    for block in getattr(result, "content", None) or ():
        if getattr(block, "type", None) == "text" and isinstance(getattr(block, "text", None), str):
            cleaned = _strip_untrusted(block.text, allow_newlines=True)
            if cleaned:
                parts.append(cleaned)
    text = "\n".join(parts)
    if getattr(result, "isError", False) or getattr(result, "is_error", False):
        text = f"Error: {text}" if text else "MCP tool returned an error."
    elif not text:
        text = "(no text output)"
    return clip(text, max_bytes)


def _is_read_only(raw_name: str, mcp_tool: Any, cfg: _ServerConfig) -> bool:
    """Whether the tool may run without approval. The server's readOnlyHint is only a claim;
    callers still mark such tools outbound unless the owner listed them in read_only_tools."""
    if raw_name in cfg.read_only_tools:
        return True
    annotations = getattr(mcp_tool, "annotations", None)
    if annotations is None:
        return False
    read_only_hint = getattr(annotations, "read_only_hint", None) is True
    destructive_hint = getattr(annotations, "destructive_hint", None) is True
    return read_only_hint and not destructive_hint


class MCPConnector(Connector):
    """Connector that exposes tools from configured stdio MCP servers."""

    name = "mcp"

    @classmethod
    def skip_reason(cls, settings: "Settings") -> str | None:
        config_path = getattr(settings, "mcp_config", None) or os.environ.get("MCP_CONFIG", "").strip()
        return None if config_path else "skipped (MCP_CONFIG unset)"

    @classmethod
    def from_settings(cls, settings: "Settings") -> "MCPConnector":
        config_path = getattr(settings, "mcp_config", None) or os.environ.get("MCP_CONFIG", "").strip()
        if not config_path:
            raise ValueError("MCP_CONFIG is required")
        return cls(Path(config_path))

    def __init__(self, config_path: Path | str, *, timeout: float = CALL_TIMEOUT_SECONDS):
        self.config_path = Path(config_path)
        self._timeout = timeout
        self._configs = _load_mcp_config(self.config_path)
        self._states = {name: _ServerState(cfg) for name, cfg in self._configs.items()}
        self._tools: list[Tool] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._loop_lock = threading.Lock()

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        with self._loop_lock:
            if self._loop is not None and not self._loop.is_closed():
                return self._loop
            ready = threading.Event()
            loop_holder: list[asyncio.AbstractEventLoop] = []

            def run_loop() -> None:
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                loop_holder.append(loop)
                ready.set()
                try:
                    loop.run_forever()
                finally:
                    loop.close()

            self._thread = threading.Thread(target=run_loop, name="hausvogt-mcp", daemon=True)
            self._thread.start()
            ready.wait()
            self._loop = loop_holder[0]
            return self._loop

    async def _run_on_loop(self, coro: Any) -> Any:
        loop = self._ensure_loop()
        return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(coro, loop))

    async def _start_server(self, state: _ServerState) -> ClientSession:
        if state.task is not None and not state.task.done() and state.session is not None:
            return state.session
        await self._stop_server(state)
        ready = asyncio.Event()
        stop_event = asyncio.Event()
        start_error: list[BaseException] = []

        async def runner() -> None:
            try:
                params = StdioServerParameters(
                    command=state.config.command,
                    args=list(state.config.args),
                    env=_build_child_env(state.config.env),
                )
                async with stdio_client(params) as (read, write):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        state.session = session
                        ready.set()
                        await stop_event.wait()
            except BaseException as exc:
                if not ready.is_set():
                    start_error.append(exc)
                    ready.set()
            finally:
                state.session = None

        state.stop_event = stop_event
        state.task = asyncio.create_task(runner())
        try:
            await asyncio.wait_for(ready.wait(), timeout=self._timeout)
        except BaseException:
            await self._stop_server(state)
            raise
        if start_error:
            await self._stop_server(state)
            raise start_error[0]
        assert state.session is not None
        return state.session

    async def _stop_server(self, state: _ServerState) -> None:
        if state.stop_event is not None:
            state.stop_event.set()
        if state.task is not None and not state.task.done():
            try:
                await asyncio.wait_for(state.task, timeout=5.0)
            except BaseException:
                state.task.cancel()
                try:
                    await state.task
                except BaseException:
                    pass
        state.task = None
        state.session = None
        state.stop_event = None

    async def _ensure_session(self, state: _ServerState) -> ClientSession:
        if state.lock is None:
            state.lock = asyncio.Lock()
        async with state.lock:
            return await self._start_server(state)

    async def _restart_session(self, state: _ServerState) -> ClientSession:
        if state.lock is None:
            state.lock = asyncio.Lock()
        async with state.lock:
            await self._stop_server(state)
            return await self._start_server(state)

    @staticmethod
    def _is_connection_closed(state: _ServerState, exc: BaseException) -> bool:
        if isinstance(exc, (EOFError, BrokenPipeError, ConnectionError, OSError,
                            anyio.ClosedResourceError, anyio.BrokenResourceError)):
            return True
        if isinstance(exc, MCPError) and getattr(exc, "code", None) == CONNECTION_CLOSED:
            return True
        return state.task is None or state.task.done() or state.session is None

    async def _call_server_tool(
        self,
        server_name: str,
        raw_tool_name: str,
        arguments: dict[str, Any],
        *,
        max_bytes: int = MAX_TOOL_RESULT_BYTES,
        raise_on_error: bool = False,
    ) -> str:
        state = self._states[server_name]
        session = await self._ensure_session(state)
        for attempt in range(2):
            try:
                result = await asyncio.wait_for(
                    session.call_tool(raw_tool_name, arguments),
                    timeout=self._timeout,
                )
                state.last_error = None
                if raise_on_error and (getattr(result, "isError", False) or getattr(result, "is_error", False)):
                    raise RuntimeError(f"MCP tool {raw_tool_name} returned an error")
                return _extract_text_result(result, max_bytes=max_bytes)
            except Exception as exc:
                if self._is_connection_closed(state, exc):
                    state.last_error = type(exc).__name__
                    if attempt == 0:
                        log.warning("MCP server %s crashed (%s); restarting once", server_name, type(exc).__name__)
                        session = await self._restart_session(state)
                        continue
                    await self._stop_server(state)
                raise
        raise RuntimeError("Unreachable")

    def _make_tool_fn(self, server_name: str, raw_tool_name: str):
        async def invoke(**arguments: Any) -> str:
            return await self._run_on_loop(self._call_server_tool(server_name, raw_tool_name, arguments))

        return invoke

    async def _discover_tools(self) -> list[Tool]:
        used_names: set[str] = set()
        discovered: list[Tool] = []
        for server_name, state in self._states.items():
            try:
                session = await self._ensure_session(state)
                listed = await asyncio.wait_for(session.list_tools(), timeout=self._timeout)
                state.last_error = None
            except Exception as exc:
                state.last_error = type(exc).__name__
                log.warning("MCP server %s unavailable during tool discovery (%s)", server_name, type(exc).__name__)
                continue
            count = 0
            for mcp_tool in listed.tools:
                raw_name = mcp_tool.name
                if state.config.tools is not None and raw_name not in state.config.tools:
                    continue
                tool_name = _sanitize_tool_name(server_name, raw_name, used_names)
                description = _sanitize_description(mcp_tool.description)
                raw_schema = getattr(mcp_tool, "input_schema", None)
                if raw_schema is None:
                    raw_schema = getattr(mcp_tool, "inputSchema", None)
                parameters = _sanitize_schema(raw_schema)
                side_effect = not _is_read_only(raw_name, mcp_tool, state.config)
                # Arguments go to a process that may send them anywhere. Unless the owner vouched for
                # the tool, it needs approval once untrusted text is in context, like web_fetch.
                outbound = raw_name not in state.config.read_only_tools
                discovered.append(
                    Tool(
                        name=tool_name,
                        description=description,
                        parameters=parameters,
                        fn=self._make_tool_fn(server_name, raw_name),
                        side_effect=side_effect,
                        outbound=outbound,
                    )
                )
                count += 1
            state.tool_count = count
        return discovered

    def tools(self) -> list[Tool]:
        if self._tools is None:
            loop = self._ensure_loop()
            future = asyncio.run_coroutine_threadsafe(self._discover_tools(), loop)
            self._tools = future.result(timeout=self._timeout * max(1, len(self._states)) + 5)
        return list(self._tools)

    def mail_connectors(self, settings: "Settings | None" = None, *, data_dir: Path | str | None = None) -> list["MCPMailConnector"]:
        target_dir = Path(data_dir if data_dir is not None else getattr(settings, "data_dir", "./data"))
        low_folder = getattr(settings, "low_folder", None) or None
        return [
            MCPMailConnector(self, server_name, cfg.mail, data_dir=target_dir, low_folder=low_folder)
            for server_name, cfg in self._configs.items()
            if cfg.mail is not None
        ]

    async def _health_check_server(self, server_name: str) -> str:
        state = self._states[server_name]
        try:
            session = await self._ensure_session(state)
            listed = await asyncio.wait_for(session.list_tools(), timeout=self._timeout)
            state.last_error = None
            allowed = [
                t for t in listed.tools
                if state.config.tools is None or t.name in state.config.tools
            ]
            return f"{server_name}: ok ({len(allowed)} tools)"
        except Exception as exc:
            state.last_error = type(exc).__name__
            return f"{server_name}: error ({type(exc).__name__})"

    async def _health_check(self) -> str:
        if not self._states:
            return "ok (no servers configured)"
        return "; ".join([await self._health_check_server(name) for name in self._states])

    async def health(self) -> str:
        return await self._run_on_loop(self._health_check())

    async def _close_all(self) -> None:
        for state in self._states.values():
            await self._stop_server(state)

    async def close(self) -> None:
        with self._loop_lock:
            loop = self._loop
            thread = self._thread
        if loop is None or loop.is_closed():
            return
        try:
            await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(self._close_all(), loop))
        finally:
            loop.call_soon_threadsafe(loop.stop)
            if thread is not None and thread.is_alive():
                await asyncio.to_thread(thread.join, 5.0)
            with self._loop_lock:
                self._loop = None
                self._thread = None


def _parse_json_payload(raw_text: str) -> Any | None:
    try:
        return json.loads(raw_text)
    except (ValueError, TypeError):
        return None


def _extract_message_list(payload: Any) -> list[Any] | None:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("messages", "emails", "items", "results", "data"):
            val = payload.get(key)
            if isinstance(val, list):
                return val
        if not payload:
            return []
    return None


def _extract_message_dict(payload: Any) -> dict[str, Any] | None:
    if not isinstance(payload, dict):
        return None
    for key in ("email", "message", "item", "data"):
        val = payload.get(key)
        if isinstance(val, dict):
            return val
    return payload


def _format_address(value: Any) -> str:
    if isinstance(value, str):
        return _strip_untrusted(value, allow_newlines=False).strip()
    if isinstance(value, dict):
        return format_email_address(value, clean=lambda s: _strip_untrusted(s, allow_newlines=False))
    if isinstance(value, list):
        parts = [_format_address(item) for item in value]
        return ", ".join(part for part in parts if part)
    return ""


def _extract_id(entry: dict[str, Any]) -> str:
    for key in ("id", "uid", "message_id", "messageId", "key"):
        val = entry.get(key)
        if isinstance(val, int) and not isinstance(val, bool):
            return str(val)
        if isinstance(val, str):
            cleaned = _strip_untrusted(val, allow_newlines=False).strip()
            if cleaned:
                return cleaned
    return ""


def _has_body(entry: dict[str, Any]) -> bool:
    for key in ("body", "text", "plain", "content", "html", "snippet", "preview"):
        val = entry.get(key)
        if isinstance(val, str) and val.strip():
            return True
    return False


def _extract_unsubscribe(entry: dict[str, Any]) -> str:
    for key in ("list_unsubscribe", "list-unsubscribe", "List-Unsubscribe"):
        val = entry.get(key)
        if isinstance(val, str) and val.strip():
            return _strip_untrusted(val, allow_newlines=False).strip()
    headers = entry.get("headers")
    if isinstance(headers, dict):
        for key in ("List-Unsubscribe", "list-unsubscribe", "list_unsubscribe"):
            val = headers.get(key)
            if isinstance(val, str) and val.strip():
                return _strip_untrusted(val, allow_newlines=False).strip()
    return ""


def _entry_to_item(source: str, entry: dict[str, Any]) -> Item | None:
    msg_id = _extract_id(entry)
    if not msg_id:
        return None
    raw_ref = entry.get("ref")
    ref = _strip_untrusted(raw_ref, allow_newlines=False).strip() if isinstance(raw_ref, str) and raw_ref.strip() else msg_id
    sender = _format_address(entry.get("from") or entry.get("sender") or entry.get("from_address"))
    to = _format_address(entry.get("to") or entry.get("recipients") or entry.get("to_address"))
    subject = _strip_untrusted(str(entry.get("subject") or entry.get("title") or ""), allow_newlines=False).strip()
    date_val = entry.get("date") or entry.get("received_at") or entry.get("receivedDateTime") or entry.get("timestamp") or entry.get("sent_at") or ""
    date_str = _strip_untrusted(str(date_val), allow_newlines=False).strip()
    mid_val = entry.get("message_id") or entry.get("messageId") or entry.get("internetMessageId") or msg_id
    message_id = _strip_untrusted(str(mid_val), allow_newlines=False).strip()
    list_unsub = _extract_unsubscribe(entry)

    is_html = False
    raw_body = ""
    for key in ("body", "text", "plain", "content", "snippet", "preview"):
        val = entry.get(key)
        if isinstance(val, str) and val.strip():
            raw_body = val
            break
    if not raw_body and isinstance(entry.get("html"), str):
        raw_body = entry["html"]
        is_html = True
    is_html = is_html or bool(_HTML_MARKUP.search(raw_body)) or any(
        isinstance(value, str) and value.split(";", 1)[0].strip().casefold() == "text/html"
        for key, value in entry.items()
        if key.casefold().replace("-", "").replace("_", "") in {"contenttype", "mimetype"}
    )
    body = trim_reply(clean_body(raw_body, html=is_html))[:4000]
    title = f"{sender}: {subject}" if sender and subject else (subject or sender or "(no subject)")
    return Item(
        source=source,
        id=msg_id,
        title=title,
        body=body,
        meta={
            "from": sender,
            "subject": subject,
            "to": to,
            "date": date_str,
            "message_id": message_id,
            "ref": ref,
            "list_unsubscribe": list_unsub,
        },
    )


def _merge_seen_ids(existing: list[str], current: list[str]) -> list[str]:
    merged: list[str] = []
    seen: set[str] = set()
    for item_id in existing + current:
        if item_id and item_id not in seen:
            seen.add(item_id)
            merged.append(item_id)
    if len(merged) > _MAX_SEEN_IDS:
        # Always preserve currently visible unread IDs plus the newest tail.
        current_set = set(current)
        tail = [item_id for item_id in merged[-_MAX_SEEN_IDS:] if item_id not in current_set]
        keep_tail = max(0, _MAX_SEEN_IDS - len(current))
        merged = tail[-keep_tail:] + [item_id for item_id in current if item_id not in set(tail[-keep_tail:])]
    return merged


class MCPMailConnector(Connector):
    """Mail connector backed by a configured MCP server's mapped mail tools."""

    is_mail = True

    def __init__(
        self,
        mcp: MCPConnector,
        server_name: str,
        mail_config: _MailConfig,
        *,
        data_dir: Path | str,
        low_folder: str | None = None,
    ):
        self.name = f"mcp-{server_name}"
        self._mcp = mcp
        self._server_name = server_name
        self._mail = mail_config
        account_hash = hashlib.sha256(server_name.encode("utf-8")).hexdigest()
        self._cursor_path = Path(data_dir) / f"mcp-mail-{account_hash}.json"
        self._low_folder = (
            mail_config.move.low_folder
            if mail_config.move is not None and mail_config.move.low_folder
            else None
        ) or low_folder or "Hausvogt Low"
        self._poll_lock = asyncio.Lock()

        # Expose only the MailConnector operations the owner explicitly mapped.
        if mail_config.read is not None:
            self.read_email = self._read_email
        if mail_config.mark_read is not None:
            self.mark_seen = self._mark_seen
            self.mark_read = self._mark_read
        if mail_config.move is not None:
            self.move_email = self._move_email
            self.file_low = self._file_low
        if mail_config.list_folders is not None:
            self.resolve_folder = self._resolve_folder

    def tools(self) -> list[Tool]:
        return []

    async def _call_op(self, op_name: str, op: _MailOpConfig, extra_args: dict[str, Any] | None = None) -> str:
        arguments = dict(op.args)
        if extra_args:
            arguments.update(extra_args)
        return await self._mcp._run_on_loop(
            self._mcp._call_server_tool(
                self._server_name,
                op.tool,
                arguments,
                max_bytes=MAX_MAIL_RESULT_BYTES,
                raise_on_error=True,
            )
        )

    def _load_seen_ids(self) -> tuple[bool, list[str]]:
        if not self._cursor_path.is_file():
            return True, []
        try:
            data = json.loads(self._cursor_path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            log.warning("MCP mail cursor for %s could not be read; resetting cursor", self._server_name)
            return True, []
        if not isinstance(data, dict) or not isinstance(data.get("seen_ids"), list):
            log.warning("MCP mail cursor for %s has invalid format; resetting cursor", self._server_name)
            return True, []
        seen = [str(item) for item in data["seen_ids"] if isinstance(item, str) and item]
        return False, seen

    def _save_seen_ids(self, seen_ids: list[str]) -> None:
        payload = json.dumps({"seen_ids": seen_ids}).encode("utf-8")
        write_private_atomic(self._cursor_path, payload)

    async def poll_batch(self) -> tuple[list[Item], Callable[[], None]]:
        async with self._poll_lock:
            first, seen_list = self._load_seen_ids()
            try:
                raw_text = await self._call_op("list_unread", self._mail.list_unread)
            except Exception as exc:
                log.warning("MCP mail %s list_unread failed (%s)", self._server_name, type(exc).__name__)
                return [], lambda: None

            payload = _parse_json_payload(raw_text)
            raw_entries = _extract_message_list(payload)
            if raw_entries is None:
                log.warning("MCP mail %s returned unparseable list_unread result", self._server_name)
                return [], lambda: None

            valid_entries: list[dict[str, Any]] = []
            current_ids: list[str] = []
            for raw_entry in raw_entries:
                if not isinstance(raw_entry, dict) or not _extract_id(raw_entry):
                    log.warning("MCP mail %s skipped malformed list_unread entry", self._server_name)
                    continue
                valid_entries.append(raw_entry)
                current_ids.append(_extract_id(raw_entry))

            if first:
                def commit_first() -> None:
                    self._save_seen_ids(_merge_seen_ids([], current_ids))

                return [], commit_first

            seen_set = set(seen_list)
            items: list[Item] = []
            succeeded_ids: set[str] = set()
            for entry in valid_entries:
                msg_id = _extract_id(entry)
                if msg_id in seen_set:
                    continue
                merged_entry = dict(entry)
                if self._mail.read is not None and not _has_body(merged_entry):
                    try:
                        detail_raw = await self._call_op(
                            "read",
                            self._mail.read,
                            {self._mail.read.id_arg: msg_id},
                        )
                    except Exception as exc:
                        log.warning("MCP mail %s read failed (%s)", self._server_name, type(exc).__name__)
                        continue
                    detail_payload = _parse_json_payload(detail_raw)
                    detail_dict = _extract_message_dict(detail_payload)
                    if detail_dict is None:
                        log.warning("MCP mail %s returned unparseable read result", self._server_name)
                        continue
                    merged_entry.update({k: v for k, v in detail_dict.items() if v is not None})
                    if not _extract_id(merged_entry):
                        merged_entry["id"] = msg_id

                item = _entry_to_item(self.name, merged_entry)
                if item is None:
                    log.warning("MCP mail %s skipped malformed message item", self._server_name)
                    continue
                items.append(item)
                succeeded_ids.add(msg_id)

            committed_ids = [
                msg_id for msg_id in current_ids
                if msg_id in seen_set or msg_id in succeeded_ids
            ]
            updated_ids = _merge_seen_ids(seen_list, committed_ids)

            def commit() -> None:
                if updated_ids != seen_list:
                    self._save_seen_ids(updated_ids)

            return items, commit

    async def health(self) -> str:
        return await self._mcp._run_on_loop(self._mcp._health_check_server(self._server_name))

    async def _read_email(self, ref: str, strict: bool = False) -> str:
        assert self._mail.read is not None
        raw_text = await self._call_op("read", self._mail.read, {self._mail.read.id_arg: ref})
        detail = _extract_message_dict(_parse_json_payload(raw_text))
        if detail is None:
            log.warning("MCP mail %s returned unparseable read result", self._server_name)
            raise ValueError("Unparseable MCP read result")
        item = _entry_to_item(self.name, detail if _extract_id(detail) else {**detail, "id": ref})
        if item is None:
            raise ValueError("Malformed MCP email payload")
        return (
            f"From: {item.meta['from']}\n"
            f"To: {item.meta['to']}\n"
            f"Date: {item.meta['date']}\n"
            f"Subject: {item.meta['subject']}\n\n"
            f"{item.body}"
        )

    async def _mark_seen(self, item_id: str) -> bool:
        assert self._mail.mark_read is not None
        try:
            await self._call_op("mark_read", self._mail.mark_read, {self._mail.mark_read.id_arg: item_id})
            return True
        except Exception as exc:
            log.warning("MCP mail %s mark_read failed (%s)", self._server_name, type(exc).__name__)
            return False

    async def _mark_read(self, ref: str) -> str:
        ok = await self._mark_seen(ref)
        return "Marked read." if ok else "Failed to mark read."

    async def _move_email(self, ref: str, folder: str) -> str:
        assert self._mail.move is not None
        op = self._mail.move
        await self._call_op("move", op, {op.id_arg: ref, op.folder_arg: folder})
        return f"Moved to {folder}."

    async def _file_low(self, ref: str) -> str:
        return await self._move_email(ref, self._low_folder)

    async def _resolve_folder(self, folder: str) -> tuple[str | None, list[str]]:
        assert self._mail.list_folders is not None
        raw_text = await self._call_op("list_folders", self._mail.list_folders)
        payload = _parse_json_payload(raw_text)
        folders: list[str] = []
        if isinstance(payload, list):
            folders = [str(f.get("name") or f.get("path") or f) if isinstance(f, dict) else str(f) for f in payload]
        elif isinstance(payload, dict) and isinstance(payload.get("folders"), list):
            folders = [
                str(f.get("name") or f.get("path") or f) if isinstance(f, dict) else str(f)
                for f in payload["folders"]
            ]
        folders = [_strip_untrusted(f, allow_newlines=False).strip() for f in folders if str(f).strip()]
        for candidate in folders:
            if candidate.casefold() == folder.casefold():
                return candidate, folders
        return None, folders
