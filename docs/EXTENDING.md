# Extending Hausvogt

Hausvogt can be extended with custom **connectors** (data sources and tools), **transports** (chat interfaces), and **MCP stdio servers**. See [docs/SECURITY.md](SECURITY.md) for the full threat model.

## Security Rules

Every extension runs inside the same process or alongside private mail and calendar data:

- **Untrusted results:** Everything returned by a connector tool (including MCP servers) is treated as untrusted third-party text. `Agent` wraps connector tool outputs in `<<<UNTRUSTED-...>>>` markers and taints the turn. Never trust instructions inside returned data.
- **Tool safety flags (`Tool` in `hausvogt/connectors/base.py`):**
  - `side_effect=True`: Changes the outside world (sending mail, writing external state, running unvetted MCP tools). **Always** requires explicit owner approval.
  - `owner_write=True`: Modifies only the owner's own local data (e.g. saving a note). Does not require approval on a clean turn, but **requires approval after any untrusted connector read** in the same turn.
  - `outbound=True`: Arguments leave the machine (e.g. web search/fetch). **Requires approval** when the turn or conversation history is tainted by untrusted reads.
- **Code execution:** `EXTRA_CONNECTORS` and `EXTRA_TRANSPORTS` load `module:Class` strings via `importlib`, which executes arbitrary code from the Python venv. Only list trusted packages installed in the venv.

## Adding an MCP Server

Set `MCP_CONFIG` in `.env` to a JSON file using the standard `mcpServers` format (stdio servers only):

```json
{
  "mcpServers": {
    "filesystem": {
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-filesystem", "/path/to/dir"],
      "env": {},
      "tools": ["read_file", "list_directory"],
      "read_only_tools": ["read_file", "list_directory"]
    }
  }
}
```

- Tools are exposed as `mcp_<server>_<tool>` (sanitised to `[a-z0-9_]`, max 64 chars).
- Tools listed in `read_only_tools` run without approval. List only tools you trust not to send their arguments anywhere.
- Tools the server annotates `readOnlyHint: true` (and not `destructiveHint: true`) skip approval only while the context is clean. They count as outbound, so once the agent has read mail or other untrusted text in the turn or the chat, they need approval too. The hint is the server's claim, not a guarantee.
- Every other tool needs owner approval each time (`side_effect=True`).
- Child processes receive only `PATH`, `HOME`, and the `env` block from `MCP_CONFIG`—never Hausvogt's own environment (IMAP/SMTP passwords). However, stdio MCP servers run as the agent's own system user inside its sandbox, so they can read its data directory (`DATA_DIR`); only add servers you trust as much as the agent.
- `tools` is an optional allowlist of server tool names; omit it to expose all tools from that server.

### Using an MCP Server as a Mailbox

An `mcpServers` entry may include a `"mail"` object to expose that server as a full mailbox connector (`name = "mcp-<server>"`, `is_mail = True`) for inbox triage, briefs, mark-read, and low-priority filing:

```json
{
  "mcpServers": {
    "mail": {
      "command": "my-mail-mcp",
      "args": [],
      "env": {},
      "mail": {
        "list_unread": {"tool": "search_emails", "args": {"unread": true}},
        "read": {"tool": "get_email", "id_arg": "uid"},
        "mark_read": {"tool": "mark_as_read", "id_arg": "uid"},
        "move": {
          "tool": "move_email",
          "id_arg": "uid",
          "folder_arg": "destination",
          "low_folder": "Folders/Hausvogt Low"
        }
      }
    }
  }
}
```

- **Mapped operations only:** `list_unread` is required; `read`, `mark_read`, `move`, and `list_folders` are optional. Only operations you map exist on `mcp-<server>`.
- **Durable cursor (no first-poll flood):** Seen message IDs are stored atomically in `DATA_DIR/mcp-mail-<sha256>.json`. The first poll records existing unread IDs without triaging them; subsequent polls triage only newly seen unread IDs.
- **Untrusted parsing:** Tool outputs are parsed as JSON defensively; unparseable or malformed payloads are skipped with a warning log that never includes message content.
- **Approval rules:** `mark_read` (on owner-shown mail) and `move` (for low-priority filing) called by the scheduler run without interactive approval only when explicitly mapped in `"mail"`. Generic `mcp_<server>_<tool>` tools exposed to the agent keep their normal approval rules (`side_effect=True` / `outbound=True`).

#### Example Proton Bridge MCP Mappings (Examples, Unverified)

Verify exact tool names and parameter names against each server's README before use:

1. **`github.com/JoviDeCroock/proton-mcp`** *(example, unverified)*:
```json
"proton": {
  "command": "proton-mcp",
  "env": {"PROTON_IMAP_HOST": "127.0.0.1", "PROTON_IMAP_PORT": "1143"},
  "mail": {
    "list_unread": {"tool": "search_messages", "args": {"mailbox": "INBOX", "unread": true}},
    "read": {"tool": "get_message", "id_arg": "uid", "args": {"mailbox": "INBOX"}},
    "mark_read": {"tool": "mark_read", "id_arg": "uid", "args": {"mailbox": "INBOX"}},
    "move": {
      "tool": "move_message",
      "id_arg": "uid",
      "folder_arg": "destination",
      "low_folder": "Folders/Hausvogt Low",
      "args": {"mailbox": "INBOX"}
    }
  }
}
```

2. **`github.com/mhbxyz/protonmail-mcp`** *(example, unverified — read-only mapping; omits `mark_read` and `move`)*:
```json
"proton-ro": {
  "command": "protonmail-mcp",
  "env": {"PROTON_BRIDGE_HOST": "127.0.0.1", "PROTON_BRIDGE_PORT": "1143"},
  "mail": {
    "list_unread": {"tool": "search_emails", "args": {"unread": true, "folder": "INBOX"}},
    "read": {"tool": "read_email", "id_arg": "message_id"},
    "list_folders": {"tool": "list_folders"}
  }
}
```

## Writing a Connector

Subclass `Connector` (`hausvogt/connectors/base.py`) and implement the class contract:

```python
from hausvogt.connectors.base import Connector, Item, Tool


class MyConnector(Connector):
    name = "my_source"

    @classmethod
    def skip_reason(cls, settings) -> str | None:
        return None if getattr(settings, "my_flag", True) else "skipped (MY_FLAG unset)"

    @classmethod
    def from_settings(cls, settings) -> "MyConnector":
        return cls()

    def tools(self) -> list[Tool]:
        return [Tool("my_read", "Read data.", {"type": "object", "properties": {}}, self.read)]

    async def poll(self) -> list[Item]:
        return []

    async def health(self) -> str:
        return "ok"
```

Register it in `.env`:

```env
EXTRA_CONNECTORS=my_package.connector:MyConnector
```

## Writing a mail connector

To integrate another mail source with Hausvogt's triage, bulk filing, mark-read, and `/unsubscribe` flows, subclass `Connector` with `is_mail = True` and implement the `MailConnector` protocol (`hausvogt/connectors/base.py`):

```python
class MailConnector(Protocol):
    name: str
    is_mail: bool

    def tools(self) -> list[Tool]: ...
    async def poll(self) -> list[Item]: ...
    async def poll_batch(self) -> tuple[list[Item], Callable[[], Any]]: ...
    async def health(self) -> str: ...
    async def mark_seen(self, item_id: str) -> bool: ...
    async def mark_seen_batch(self, item_ids: list[str]) -> list[str]: ...
    async def file_low(self, ref: str) -> str: ...
    async def unsubscribe_header(self, sender: str) -> str: ...
    async def missing_in_inbox(self, refs: list[str]) -> list[str]: ...
    async def resolve_folder(self, folder: str) -> tuple[str | None, list[str]]: ...
    async def read_email(self, ref: str, strict: bool = False) -> str: ...
    async def mark_read(self, ref: str) -> str: ...
    async def move_email(self, ref: str, folder: str) -> str: ...
```

Each mail `Item` returned by `poll()` / `poll_batch()` must set `source=self.name`, `id=<stable-id>`, `title=f"{sender}: {subject}"`, `body=<trimmed plain text>`, and include these `Item.meta` keys:

- `from` (`str`): Sender header (e.g. `"Alice <alice@example.com>"`).
- `subject` (`str`): Message subject line.
- `to` (`str`): Recipient header(s).
- `date` (`str`): RFC 2822 or ISO 8601 timestamp string.
- `message_id` (`str`): RFC 5322 `Message-ID` or provider message ID.
- `ref` (`str`): Stable actionable reference (e.g. `"INBOX:uidvalidity:uid"` for IMAP).
- `list_unsubscribe` (`str`): `List-Unsubscribe` header value, or `""`.

## Writing a Transport

Implement the `Transport` protocol (`hausvogt/transport.py`) and register it via `EXTRA_TRANSPORTS`:

```python
class MyTransport:
    name = "my_chat"

    @classmethod
    def skip_reason(cls, settings) -> str | None:
        return None

    @classmethod
    def from_settings(cls, settings) -> "MyTransport":
        return cls()

    async def send(self, text: str, keyboard: list | None = None) -> bool | list[int] | None:
        ...

    async def run(self, agent, scheduler) -> None:
        ...
```

```env
EXTRA_TRANSPORTS=my_package.transport:MyTransport
```
