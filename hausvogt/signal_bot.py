"""Signal transport over a local signal-cli JSON-RPC daemon.

signal-cli runs as its own sandboxed service and exposes newline-delimited
JSON-RPC 2.0 on a loopback TCP port. This transport sends to and receives from
the owner's Signal number only. Signal has no inline buttons, so staged actions
are approved by replying "approve 1" or "decline 1", or by reacting 👍 or 👎 to the approval message.

The bot's own account (SIGNAL_ACCOUNT) is registered once on the server; the
owner messages it from their personal Signal (SIGNAL_OWNER).
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import time
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from .agent import Agent, PendingAction
from .llm import is_invisible
from .transport import REPLY_MESSAGES, SIGNAL_MESSAGE_LIMIT, dispatch, parse_command, resolve_approval, split_message, strip_markdown
from .workspace import WorkspaceError, text_bytes

if TYPE_CHECKING:
    from .scheduler import Scheduler

log = logging.getLogger(__name__)

_REPLY_LIMIT = 200
_IMAGE_MODE = Path("/run/hausvogt-image/enabled")
_IMAGE_URL = "http://127.0.0.1:12345/v1/images/generations"
_TEACH_PROMPT = "Noted. To teach me, reply /bad followed by what I should have done."
_KEEPALIVE_INTERVAL = 7 * 24 * 3600
_KEEPALIVE_CHECK = 6 * 3600
_KEEPALIVE_TEXT = (
    "Weekly check: your Hausvogt Signal link is alive. (This keeps the link exercised, but does not "
    "keep a Google Voice number from being reclaimed — use the number's own app now and then for that.)"
)
_APPROVE = re.compile(r"^\s*(approve|yes|ok|okay|confirm|decline|reject|deny|no)\b\s*(\d*)\s*$", re.IGNORECASE)
_YES = {"approve", "yes", "ok", "okay", "confirm"}
_DECISION_WORDS = _YES | {"decline", "reject", "deny", "no"}


def parse_decisions(text: str) -> list[tuple[str, int]] | None:
    """Several numbered decisions in one message, like "approve 2 and 3" or "approve 2 decline 3".
    None unless the whole message is decision words, numbers, commas and "and", each number after a word."""
    tokens = re.findall(r"[a-z]+|\d+|[,&]", text.lower())
    if "".join(tokens) != re.sub(r"[\s.!]", "", text.lower()) or not tokens or tokens[0] not in _DECISION_WORDS:
        return None
    decisions, word, numbered = [], "", True
    for token in tokens:
        if token in _DECISION_WORDS:
            if not numbered:
                return None  # "approve decline 2" names nothing for the first word.
            word, numbered = token, False
        elif token.isdecimal():
            decisions.append((word, int(token)))
            numbered = True
        elif token not in {",", "&", "and"}:
            return None
    return decisions if numbered and len(decisions) > 1 else None


_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def normalize_number(value: str) -> str:
    """Keep a leading + and digits only, so formatting differences still match the owner."""
    value = value.strip()
    return "+" + re.sub(r"\D", "", value) if value.startswith("+") else re.sub(r"\D", "", value)


def normalize_owner(value: str) -> str:
    """A Signal ID (UUID) in lower case, or a phone number in +digits form."""
    found = _UUID.search(value.lower())
    return found[0] if found else normalize_number(value)


class SignalBot:
    name: str = "signal"

    @classmethod
    def skip_reason(cls, settings: Any) -> str | None:
        if settings.signal_account and settings.signal_owner:
            return None
        return "skipped (SIGNAL_ACCOUNT/SIGNAL_OWNER unset)"

    @classmethod
    def from_settings(cls, settings: Any) -> "SignalBot":
        return cls(
            settings.signal_host,
            settings.signal_port,
            settings.signal_account,
            settings.signal_owner,
            state_dir=settings.data_dir,
        )

    def __init__(self, host: str, port: int, account: str, owner: str, state_dir=None):
        self.host = host
        self.port = port
        self.account = account
        self._image_lock = asyncio.Lock()
        # SIGNAL_OWNER is a number, a Signal ID, or both separated by a comma. Signal leaves out the
        # sender's number when they hide it, so the ID is what identifies the owner then.
        self.owners = {normalize_owner(part) for part in owner.split(",") if part.strip()} - {"", "+"}
        self.owner = next((o for o in self.owners if _UUID.fullmatch(o)), next(iter(sorted(self.owners)), ""))
        self._keepalive_path = Path(state_dir) / "signal-keepalive.json" if state_dir else None
        self._writer: asyncio.StreamWriter | None = None
        self._next_id = 0
        self._requests: dict[int, asyncio.Future] = {}
        self._write_lock = asyncio.Lock()
        self._files_lock = asyncio.Lock()
        self._workspace_files: list[str] = []
        self._strangers: set[str] = set()
        self._logged_group_message = False
        self._agent: Agent | None = None
        self._scheduler: "Scheduler | None" = None

    def match_quote(self, sent: str, quoted: str, *, min_prefix: int = 0) -> bool:
        """Signal may quote only the start of a long message, so match on the quoted prefix."""
        return sent == quoted or (len(quoted) >= min_prefix and sent.startswith(quoted))

    async def _request(self, method: str, **params):
        if self._writer is None:
            raise RuntimeError("Signal daemon is not connected")
        self._next_id += 1
        request_id = self._next_id
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        self._requests[request_id] = future
        payload = json.dumps({"jsonrpc": "2.0", "method": method, "params": params, "id": request_id})
        async with self._write_lock:
            self._writer.write(payload.encode("utf-8") + b"\n")
            await self._writer.drain()
        try:
            return await asyncio.wait_for(future, timeout=60)
        finally:
            self._requests.pop(request_id, None)

    async def send(self, text: str, keyboard: list | None = None, *, exact: bool = False,
                   owner_request: str = "", tools_run=(), rateable: bool = True):
        # Signal has no buttons: link buttons become plain lines; tap-only buttons are dropped.
        links = [f"{button['text']}: {button['url']}" for row in keyboard or () for button in row if button.get("url")]
        if links:
            text += "\n\n" + "\n".join(links)
        # An approval preview must show the staged arguments exactly, Markdown and whitespace included,
        # so the owner approves what will actually run. Invisible characters are still removed.
        text = "".join(char for char in text if not is_invisible(char)) if exact else strip_markdown(text)
        timestamps = []
        for chunk in split_message(text, SIGNAL_MESSAGE_LIMIT, exact=exact):
            if exact or chunk.strip():
                result = await self._request("send", recipient=[self.owner], message=chunk)
                if isinstance(result, dict) and isinstance(result.get("timestamp"), int):
                    timestamp = result["timestamp"]
                    timestamps.append(timestamp)
                    if self._agent is not None and rateable:
                        memory = self._agent.memory
                        replies = memory.numbered_list(REPLY_MESSAGES) or {}
                        replies[str(timestamp)] = {"time": time.time(), "owner_request": owner_request,
                                                   "tools": list(tools_run)}
                        latest = sorted(replies, key=int)[-_REPLY_LIMIT:]
                        memory.save_numbered_list(REPLY_MESSAGES, {key: replies[key] for key in latest})
        return timestamps

    async def _send_approval(self, action: PendingAction):
        number = self._agent.memory.signal_approval_number(action.id)
        sent = await self.send(f"{number}. {action.preview()}\n\n"
                               f"👍 or \"approve {number}\" · 👎 or \"decline {number}\"", exact=True, rateable=False)
        # A reaction names the message it targets by its sent timestamp.
        messages = self._agent.memory.numbered_list("signal-approval-messages") or {}
        messages.update({str(timestamp): number for timestamp in sent})
        self._agent.memory.save_numbered_list("signal-approval-messages", dict(list(messages.items())[-100:]))

    async def _handle_reaction(self, reaction: dict):
        """Handle thumbs on approval prompts or rate ordinary replies."""
        emoji = str(reaction.get("emoji") or "")
        if reaction.get("isRemove") or not emoji.startswith(("👍", "👎")):
            return
        target = str(reaction.get("targetSentTimestamp"))
        number = (self._agent.memory.numbered_list("signal-approval-messages") or {}).get(target)
        positive = emoji.startswith("👍")
        if number is not None:
            if number in self._agent.memory.signal_approvals():
                await self._resolve_approval("approve" if positive else "decline", str(number))
            return
        reply = (self._agent.memory.numbered_list(REPLY_MESSAGES) or {}).get(target)
        if reply is None or not self._matches_account(reaction, "targetAuthor"):
            return
        added = self._agent.memory.record_reply_feedback(int(target), self._scheduler.now().timestamp(),
                                                        positive, reply["owner_request"], reaction=True)
        if added and not positive:
            await self.send(_TEACH_PROMPT, rateable=False)

    def _matches_account(self, target: dict, key: str) -> bool:
        # Some Signal clients expose only a service ID. The sent timestamp identifies
        # the message in that case. Check the account number whenever it is available.
        author = normalize_owner(str(target.get(f"{key}Number") or target.get(key)
                                     or target.get(f"{key}Uuid") or ""))
        account = normalize_owner(self.account)
        if author == account:
            return True
        if author in self.owners:
            return False
        return not author or bool(_UUID.fullmatch(author)) != bool(_UUID.fullmatch(account))

    async def _resolve_approval(self, word: str, number_text: str) -> bool:
        pending = self._agent.memory.signal_approvals()
        if not pending and not number_text:
            return False
        if number_text:
            number = int(number_text)
        elif len(pending) == 1:
            number = next(iter(pending))
        else:
            await self.send(f"Several actions are waiting. Reply \"approve N\" with a number from "
                            f"{min(pending)} to {max(pending)}.")
            return True
        action_id = pending.get(number)
        if action_id is None:
            await self.send(f"No action numbered {number} is waiting.")
            return True
        decision = "approve" if word.lower() in _YES else "reject"
        result = await resolve_approval(self._agent, decision, action_id)
        await self.send(result or "Done.")
        return True

    def _is_owner(self, *sources: str) -> bool:
        if any(normalize_owner(source) in self.owners for source in sources if source):
            return True
        source = next((source for source in sources if source), "")
        if source and source not in self._strangers:
            self._strangers.add(source)
            log.info("Ignoring Signal message from a non-owner sender %s", source)
        return False

    async def _workspace_command(self, words: list[str]):
        async with self._files_lock:
            workspace = self._agent.workspace
            try:
                if words[0].lower() == "/files":
                    if len(words) != 1:
                        await self.send("Use /files to list workspace files.", rateable=False)
                        return
                    names = await workspace.list_files()
                    lines = [f"{number}. {name}" for number, name in enumerate(names, 1)]
                    await self.send("\n".join(lines) or "Workspace is empty.", exact=True, rateable=False)
                    self._workspace_files = names
                    return
                if len(words) != 2 or not re.fullmatch(r"[1-9][0-9]?", words[1]):
                    await self.send("Use /file N with a number from /files.", rateable=False)
                    return
                number = int(words[1])
                if number > len(self._workspace_files):
                    await self.send("Send /files for the current numbers.", rateable=False)
                    return
                name = self._workspace_files[number - 1]
                data = text_bytes(await workspace.read_file(name))
            except WorkspaceError as error:
                await self.send(str(error), rateable=False)
                return
            # An inline attachment preserves the daemon's filesystem isolation.
            filename = name if name.lower().endswith(".txt") else f"{name}.txt"
            encoded = base64.b64encode(data).decode("ascii")
            attachment = f"data:text/plain;filename={filename};base64,{encoded}"
            await self._request("send", recipient=[self.owner], message=name, attachments=[attachment])

    async def _generate_image(self, prompt: str):
        # sd-server reserves this marker for JSON generation options inside the prompt.
        if "sd_cpp_extra_args" in prompt.lower():
            await self.send("Send a plain text image prompt.", rateable=False)
            return
        if self._image_lock.locked():
            await self.send("An image is already generating.", rateable=False)
            return
        async with self._image_lock:
            await self.send("Generating, about a minute", exact=True, rateable=False)
            try:
                async with httpx.AsyncClient(trust_env=False, timeout=httpx.Timeout(300, connect=5)) as client:
                    response = await client.post(_IMAGE_URL, json={
                        "prompt": prompt, "n": 1, "size": "512x512", "output_format": "png",
                    })
                    response.raise_for_status()
                encoded = response.json()["data"][0]["b64_json"]
                if not base64.b64decode(encoded, validate=True).startswith(b"\x89PNG\r\n\x1a\n"):
                    raise ValueError("Expected PNG data")
            except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as exc:
                log.warning("Image generation failed (%s)", type(exc).__name__)
                await self.send("I couldn't generate the image. Please try again.", rateable=False)
                return
            attachment = f"data:image/png;filename=hausvogt.png;base64,{encoded}"
            await self._request("send", recipient=[self.owner], message="", attachments=[attachment])

    async def _handle_envelope(self, envelope: dict):
        data = envelope.get("dataMessage")
        if not isinstance(data, dict):
            return  # Receipts, typing indicators, reactions, and sync messages carry no dataMessage.
        if data.get("groupInfo") or data.get("groupV2"):
            if not self._logged_group_message:
                self._logged_group_message = True
                log.info("Ignoring Signal group message")
            return
        sources = [str(envelope.get(key) or "") for key in ("sourceUuid", "sourceNumber", "source")]
        if isinstance(data.get("reaction"), dict):
            if self._is_owner(*sources):
                await self._handle_reaction(data["reaction"])
            return
        text = (data.get("message") or "").strip()
        if not text or not self._is_owner(*sources):
            return
        words = text.split(maxsplit=2)
        command = parse_command(words[0])
        if command in {"/files", "/file"}:
            words[0] = command
            await self._workspace_command(words)
            return
        match = _APPROVE.match(text)
        if match and await self._resolve_approval(match[1], match[2]):
            return
        decisions = parse_decisions(text)
        if decisions and self._agent.memory.signal_approvals():
            for word, number in decisions:
                await self._resolve_approval(word, str(number))
            return
        if not text.startswith("/") and _IMAGE_MODE.is_file():
            await self._generate_image(text)
            return
        quote = data.get("quote")
        if not isinstance(quote, dict):
            quote = {}
        quote_id = quote.get("id")
        quote_timestamp = None
        if quote:
            quote_timestamp = quote_id if type(quote_id) is int and self._matches_account(quote, "author") else 0
        ts = data.get("timestamp") if isinstance(data.get("timestamp"), (int, float)) else envelope.get("timestamp")
        update_age = None
        if isinstance(ts, (int, float)):
            ts_sec = float(ts) / 1000.0 if ts > 1e12 else float(ts)
            update_age = max(0.0, time.time() - ts_sec)
        send = partial(self.send, owner_request=text)

        async def send_reply(reply):
            await send(reply.text, tools_run=getattr(reply, "tools_run", ()))

        await dispatch(text, quote.get("text") or "",
                       self._agent, self._scheduler, send, self._send_approval, update_age=update_age,
                       channel="signal", quote_id=quote_id if isinstance(quote_id, int) else None,
                       quote_timestamp=quote_timestamp, send_reply=send_reply,
                       send_feedback=partial(self.send, rateable=False), transport=self)

    def _dispatch_line(self, line: bytes):
        try:
            message = json.loads(line)
        except ValueError:
            return
        request_id = message.get("id")
        if request_id is not None and request_id in self._requests:
            future = self._requests[request_id]
            if not future.done():
                if "error" in message:
                    future.set_exception(RuntimeError(str(message["error"])))
                else:
                    future.set_result(message.get("result"))
            return
        if message.get("method") == "receive":
            envelope = (message.get("params") or {}).get("envelope")
            if isinstance(envelope, dict):
                asyncio.create_task(self._guarded(envelope))

    async def _guarded(self, envelope: dict):
        try:
            await self._handle_envelope(envelope)
        except Exception as exc:
            log.warning("Signal message failed (%s)", type(exc).__name__)

    def _keepalive_due(self, now: float) -> bool:
        if self._keepalive_path is None:
            return False
        try:
            last = json.loads(self._keepalive_path.read_text())["at"]
        except (OSError, ValueError, KeyError, TypeError):
            last = 0
        return now - last >= _KEEPALIVE_INTERVAL

    def _record_keepalive(self, now: float):
        if self._keepalive_path is not None:
            tmp = self._keepalive_path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"at": now}))
            tmp.replace(self._keepalive_path)

    async def _keepalive_loop(self):
        # Exercise the Signal link weekly so the owner notices if it ever goes quiet.
        # On first run, record the time without sending, so a fresh install stays silent for a week.
        if self._keepalive_path is not None and not self._keepalive_path.exists():
            self._record_keepalive(time.time())
        while True:
            try:
                if self._writer is not None and self._keepalive_due(time.time()):
                    await self.send(_KEEPALIVE_TEXT)
                    self._record_keepalive(time.time())
            except Exception as exc:
                log.warning("Signal keepalive failed (%s)", type(exc).__name__)
            await asyncio.sleep(_KEEPALIVE_CHECK)

    async def run(self, agent: Agent, scheduler: "Scheduler"):
        self._agent, self._scheduler = agent, scheduler
        keepalive = asyncio.create_task(self._keepalive_loop())
        delay = 1
        try:
            while True:
                try:
                    reader, writer = await asyncio.open_connection(self.host, self.port)
                    self._writer = writer
                    log.info("Signal daemon connected on %s:%d", self.host, self.port)
                    delay = 1
                    while True:
                        line = await reader.readline()
                        if not line:
                            raise ConnectionError("Signal daemon closed the connection")
                        self._dispatch_line(line)
                except Exception as exc:
                    log.warning("Signal connection lost (%s); retrying in %ss", type(exc).__name__, delay)
                    self._writer = None
                    for future in self._requests.values():
                        if not future.done():
                            future.set_exception(ConnectionError("Signal daemon disconnected"))
                    self._requests.clear()
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, 60)
        finally:
            keepalive.cancel()
