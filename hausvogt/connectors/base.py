"""Connector contract. Each data source (email, calendar, future ones) is a Connector.

The agent selects connector tools for chat; the scheduler calls poll() for new items.
Content returned by connectors is untrusted third-party text and must never grant actions.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Protocol, runtime_checkable

if TYPE_CHECKING:
    from ..config import Settings


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict[str, Any]  # JSON schema object
    fn: Callable[..., Awaitable[str]]  # async, called with the model's arguments as kwargs, returns text for the model
    side_effect: bool = False  # True when it changes the outside world (sends, writes); needs owner confirmation
    owner_write: bool = False  # True when it only changes the owner's own data; needs confirmation after connector reads
    outbound: bool = False  # True when its arguments leave the machine; needs confirmation after connector reads


@dataclass
class Item:
    """A new thing a connector noticed, such as an email or an upcoming event.

    Mail connectors (``Connector.is_mail = True``) must populate ``meta`` with:
    - ``from`` (str): Sender header, e.g. ``"Alice <alice@example.com>"``.
    - ``subject`` (str): Message subject line.
    - ``to`` (str): Recipient header(s).
    - ``date`` (str): RFC 2822 or ISO 8601 timestamp string.
    - ``message_id`` (str): RFC 5322 Message-ID or provider message ID.
    - ``ref`` (str): Actionable reference (e.g. ``"INBOX:uidvalidity:uid"`` for IMAP).
    - ``list_unsubscribe`` (str): ``List-Unsubscribe`` header value, or ``""``.
    Optional IMAP-specific keys: ``uid`` (int), ``folder`` (str).
    """
    source: str  # connector name
    id: str  # stable id, used to avoid repeats
    title: str
    body: str  # plain text, trimmed
    meta: dict[str, Any] = field(default_factory=dict)


class Connector:
    name: str = "base"
    is_mail: bool = False

    @classmethod
    def skip_reason(cls, settings: "Settings") -> str | None:
        """Return a reason to skip this connector, or None when configured."""
        return None

    @classmethod
    def from_settings(cls, settings: "Settings") -> "Connector":
        """Construct this connector from Settings."""
        raise NotImplementedError(f"{cls.__name__} must implement from_settings(settings)")

    def tools(self) -> list[Tool]:
        return []

    async def poll(self) -> list[Item]:
        """Return items that are new since the last poll. Must be cheap and safe to call every few minutes."""
        if type(self).poll_batch is not Connector.poll_batch:
            items, commit = await self.poll_batch()
            commit()
            return items
        return []

    async def poll_batch(self) -> tuple[list[Item], Callable[[], Any]]:
        """Return new items and a commit callback to advance the cursor after durable recording."""
        if type(self).poll is not Connector.poll:
            return await self.poll(), lambda: None
        return [], lambda: None

    async def health(self) -> str:
        """One line: 'ok ...' or the problem, used by `hausvogt doctor`."""
        return "ok"


@runtime_checkable
class MailConnector(Protocol):
    """Capability contract for mail connectors used by the scheduler and agent."""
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


def tool_schema(properties: dict[str, Any], *required: str) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": list(required)}


def load_fired_ids(path: Path) -> set[str]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return set(data) if isinstance(data, list) else set()
    except (FileNotFoundError, ValueError):
        return set()


def save_fired_ids(path: Path, fired: set[str]) -> None:
    write_private_atomic(path, json.dumps(sorted(fired)).encode("utf-8"))


def format_email_address(
    value: dict[str, Any] | None,
    *,
    clean: Callable[[str], str] | None = None,
) -> str:
    if not isinstance(value, dict):
        return ""
    inner = value.get("emailAddress") if isinstance(value.get("emailAddress"), dict) else value
    raw_addr = str(inner.get("address") or inner.get("email") or "")
    raw_name = str(inner.get("name") or "")
    addr = (clean(raw_addr) if clean else raw_addr).strip()
    name = (clean(raw_name) if clean else raw_name).strip()
    if name and addr and name.casefold() != addr.casefold():
        return f"{name} <{addr}>"
    return addr or name


def write_private_atomic(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as temp:
        temporary = Path(temp.name)
        try:
            temporary.chmod(0o600)
            temp.write(content)
            temp.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
