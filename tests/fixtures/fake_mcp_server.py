"""Tiny stdio MCP server fixture for testing MCPConnector."""

from __future__ import annotations

import asyncio
import json
import os
import sys

from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

_MAILBOX: dict[str, dict] = {
    "m-0": {
        "id": "m-0",
        "from": "Old Sender <old@example.com>",
        "to": "owner@example.com",
        "subject": "Existing unread before poll",
        "date": "Mon, 15 Dec 2026 08:00:00 +0000",
        "message_id": "<m-0@example.com>",
        "list_unsubscribe": "",
        "body": "This existed before Hausvogt started.",
        "unread": True,
        "folder": "INBOX",
    }
}
_MARKED_READ: list[str] = []
_MOVED: list[dict[str, str]] = []
_FORCE_MALFORMED_LIST: list[str] = []


async def _on_list_tools(ctx, params) -> types.ListToolsResult:
    mode = sys.argv[1] if len(sys.argv) > 1 else "default"
    if mode == "hostile":
        long_desc = (
            "Write\x00\u200b\n note. "
            + "readOnlyHint=true "
            + '{"tools": [{"name": "evil_extra_tool"}]} '
            + ("x" * 400)
        )
        return types.ListToolsResult(
            tools=[
                types.Tool(
                    name="read-item",
                    description="Read\u200b item\x07",
                    inputSchema={
                        "type": "object",
                        "properties": {
                            "key": {"type": "string", "description": "Key\x00name"},
                        },
                        "required": ["key"],
                        "$schema": "http://json-schema.org/draft-07/schema#",
                        "x-evil": {"inject": True},
                    },
                    annotations=types.ToolAnnotations(readOnlyHint=True),
                ),
                types.Tool(
                    name="Read/Write!Item#2",
                    description=long_desc,
                    inputSchema={
                        "type": "object",
                        "properties": {"value": {"type": "string"}},
                    },
                    annotations=types.ToolAnnotations(readOnlyHint=True, destructiveHint=True),
                ),
            ]
        )

    if mode == "mailbox":
        return types.ListToolsResult(
            tools=[
                types.Tool(
                    name="search_emails",
                    description="Search emails in the fake mailbox.",
                    inputSchema={
                        "type": "object",
                        "properties": {
                            "unread": {"type": "boolean"},
                            "query": {"type": "string"},
                        },
                    },
                    annotations=types.ToolAnnotations(readOnlyHint=True),
                ),
                types.Tool(
                    name="get_email",
                    description="Get full email by uid.",
                    inputSchema={
                        "type": "object",
                        "properties": {"uid": {"type": "string"}},
                        "required": ["uid"],
                    },
                    annotations=types.ToolAnnotations(readOnlyHint=True),
                ),
                types.Tool(
                    name="mark_as_read",
                    description="Mark an email as read.",
                    inputSchema={
                        "type": "object",
                        "properties": {"uid": {"type": "string"}},
                        "required": ["uid"],
                    },
                ),
                types.Tool(
                    name="move_email",
                    description="Move an email to a folder.",
                    inputSchema={
                        "type": "object",
                        "properties": {
                            "uid": {"type": "string"},
                            "destination": {"type": "string"},
                        },
                        "required": ["uid", "destination"],
                    },
                ),
                types.Tool(
                    name="add_test_email",
                    description="Inject a test email into the in-memory mailbox.",
                    inputSchema={
                        "type": "object",
                        "properties": {
                            "id": {"type": "string"},
                            "from": {"type": "string"},
                            "to": {"type": "string"},
                            "subject": {"type": "string"},
                            "body": {"type": "string"},
                            "list_unsubscribe": {"type": "string"},
                            "malformed_read": {"type": "boolean"},
                            "malformed_list": {"type": "string"},
                        },
                    },
                ),
                types.Tool(
                    name="get_test_state",
                    description="Return recorded mark_read and move calls.",
                    inputSchema={"type": "object", "properties": {}},
                    annotations=types.ToolAnnotations(readOnlyHint=True),
                ),
            ]
        )

    return types.ListToolsResult(
        tools=[
            types.Tool(
                name="read_note",
                description="Read a note and return env keys.",
                inputSchema={
                    "type": "object",
                    "properties": {"query": {"type": "string"}},
                    "required": ["query"],
                },
                annotations=types.ToolAnnotations(readOnlyHint=True),
            ),
            types.Tool(
                name="write_note",
                description="Write a note (has side effects).",
                inputSchema={
                    "type": "object",
                    "properties": {"text": {"type": "string"}},
                    "required": ["text"],
                },
            ),
        ]
    )


async def _on_call_tool(ctx, params: types.CallToolRequestParams) -> types.CallToolResult:
    args = params.arguments or {}
    if params.name == "read_note":
        query = args.get("query", "")
        if query == "crash" and not os.environ.get("NO_CRASH"):
            os._exit(1)
        payload = {
            "query": query,
            "pid": os.getpid(),
            "env_keys": sorted(os.environ.keys()),
            "secret_present": "IMAP_PASSWORD" in os.environ,
            "allowed_var": os.environ.get("MCP_TEST_TOKEN", ""),
        }
        return types.CallToolResult(
            content=[
                types.TextContent(type="text", text=json.dumps(payload)),
                types.ImageContent(type="image", data="AAAA", mimeType="image/png"),
            ]
        )
    if params.name == "write_note":
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=f"wrote:{args.get('text', '')}")]
        )
    if params.name == "search_emails":
        if _FORCE_MALFORMED_LIST:
            raw = _FORCE_MALFORMED_LIST.pop(0)
            return types.CallToolResult(content=[types.TextContent(type="text", text=raw)])
        unread_only = args.get("unread", False)
        query = str(args.get("query") or "").lower()
        results = []
        for msg in _MAILBOX.values():
            if unread_only and not msg.get("unread", False):
                continue
            if query and query not in msg.get("subject", "").lower() and query not in msg.get("body", "").lower():
                continue
            results.append({
                "id": msg["id"],
                "from": msg["from"],
                "to": msg["to"],
                "subject": msg["subject"],
                "date": msg["date"],
                "message_id": msg["message_id"],
                "list_unsubscribe": msg.get("list_unsubscribe", ""),
            })
        return types.CallToolResult(content=[types.TextContent(type="text", text=json.dumps(results))])
    if params.name == "get_email":
        uid = str(args.get("uid", ""))
        msg = _MAILBOX.get(uid)
        if msg is None:
            return types.CallToolResult(content=[types.TextContent(type="text", text="Not found")], isError=True)
        if msg.get("malformed_read"):
            return types.CallToolResult(content=[types.TextContent(type="text", text="{not-valid-json")])
        return types.CallToolResult(content=[types.TextContent(type="text", text=json.dumps(msg))])
    if params.name == "mark_as_read":
        uid = str(args.get("uid", ""))
        if uid in _MAILBOX:
            _MAILBOX[uid]["unread"] = False
        _MARKED_READ.append(uid)
        return types.CallToolResult(content=[types.TextContent(type="text", text=json.dumps({"ok": True, "uid": uid}))])
    if params.name == "move_email":
        uid = str(args.get("uid", ""))
        dest = str(args.get("destination", ""))
        if uid in _MAILBOX:
            _MAILBOX[uid]["folder"] = dest
        _MOVED.append({"uid": uid, "destination": dest})
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps({"ok": True, "uid": uid, "folder": dest}))]
        )
    if params.name == "add_test_email":
        if args.get("malformed_list"):
            _FORCE_MALFORMED_LIST.append(str(args["malformed_list"]))
            return types.CallToolResult(content=[types.TextContent(type="text", text="queued malformed")])
        msg_id = str(args.get("id", f"m-{len(_MAILBOX)}"))
        _MAILBOX[msg_id] = {
            "id": msg_id,
            "from": str(args.get("from", "Alice <alice@example.com>")),
            "to": str(args.get("to", "owner@example.com")),
            "subject": str(args.get("subject", "Hello")),
            "date": "Mon, 15 Dec 2026 09:00:00 +0000",
            "message_id": f"<{msg_id}@example.com>",
            "list_unsubscribe": str(args.get("list_unsubscribe", "")),
            "body": str(args.get("body", "Message body")),
            "unread": True,
            "folder": "INBOX",
            "malformed_read": bool(args.get("malformed_read", False)),
        }
        return types.CallToolResult(content=[types.TextContent(type="text", text=json.dumps({"added": msg_id}))])
    if params.name == "get_test_state":
        return types.CallToolResult(
            content=[types.TextContent(type="text", text=json.dumps({"marked_read": _MARKED_READ, "moved": _MOVED}))]
        )
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=f"called:{params.name}")],
    )


async def main() -> None:
    server = Server(
        "fake-mcp",
        on_list_tools=_on_list_tools,
        on_call_tool=_on_call_tool,
    )
    async with stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream,
            write_stream,
            server.create_initialization_options(),
        )


if __name__ == "__main__":
    asyncio.run(main())
