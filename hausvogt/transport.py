"""Chat-command dispatch for the owner's transport (Signal).

The transport verifies the owner, then hands each message here. Staged actions
are rendered through the send_approval callback the transport provides.
"""
from __future__ import annotations

import logging
import re
import time
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Protocol, runtime_checkable

from .agent import Agent, PendingAction, Reply
from .connectors.notes import NotesConnector
from .learning import accuracy_text, approved_feedback
from .llm import chat_timing, clip, is_invisible

log = logging.getLogger(__name__)

if TYPE_CHECKING:
    from .scheduler import Scheduler

HELP = (
    "Send a message to chat with Hausvogt.\n"
    "/brief — morning brief\n/inbox — recent inbox triage\n/today — today's calendar\n"
    "/ignore 2 — stop mentioning email 2 from the last list (/ignore all for every listed email)\n"
    "/archive 2, /reply 2 — archive email 2, or draft a reply to it\n"
    "Reply to a quoted urgent alert with archive, reply or ignore, or type the action after a quoted inbox summary.\n"
    "/low 2 — like /ignore, and future mail from that sender is filed low (/low all for every one)\n/todos — Urgent and Longer term todos\n"
    "/top3 — set today's top 3 (/top3 thesis, gym, u1, l2)\n/checkin — check in on today's top 3\n"
    "/unsubscribe — low-priority senders this week (then /unsubscribe draft or /unsubscribe low)\n/note text — add a line to today's daily note\n"
    "/notes — recent notes (/notes N to read, /notes words to search)\n"
    "/style — writing style profile\n/accuracy — triage overrides over 7 and 30 days\n"
    "/files — list workspace files\n/file N — receive workspace file N as an attachment\n"
    "/good [note], /bad [note] — rate a quoted or recent Hausvogt reply and optionally teach a lesson\n"
    "/feedback — show reply ratings and lessons\n/feedback forget N — remove lesson N\n/help — commands"
)
COMMANDS = frozenset({
    "/accuracy", "/archive", "/bad", "/brief", "/checkin", "/feedback", "/file", "/files",
    "/good", "/help", "/ignore", "/inbox", "/low", "/note", "/notes", "/reply",
    "/start", "/style", "/today", "/todos", "/top3", "/unsubscribe",
})

REPLY_MESSAGES = "signal-reply-messages"
# Signal's practical text limit is around 2000 characters.
SIGNAL_MESSAGE_LIMIT = 1800
# send(text, keyboard=None) delivers a message and may return the sent message IDs.
Send = Callable[..., Awaitable[bool | list[int] | list[str] | list[int | str] | None]]
SendApproval = Callable[[PendingAction], Awaitable[None]]


@runtime_checkable
class Transport(Protocol):
    """Contract for owner chat transports (Signal, Matrix, terminal, etc.).

    Transports without interactive button keyboards render link buttons
    (``{"text": ..., "url": ...}``) as plain text lines and drop tap-only buttons.
    """

    name: str

    @classmethod
    def skip_reason(cls, settings: Any) -> str | None: ...

    @classmethod
    def from_settings(cls, settings: Any) -> "Transport": ...

    async def send(self, text: str, keyboard: list | None = None) -> bool | list[int | str] | None: ...

    def match_quote(self, sent: str, quoted: str, *, min_prefix: int = 0) -> bool: ...

    async def run(self, agent: Agent, scheduler: "Scheduler") -> None: ...


def quote_matches(transport: Transport | None, sent: str, quoted: str, *, min_prefix: int = 0) -> bool:
    """Match a quoted reply against a sent message via the transport's rules, or exact match by default."""
    if transport is not None and hasattr(transport, "match_quote"):
        return transport.match_quote(sent, quoted, min_prefix=min_prefix)
    return sent == quoted


def split_message(text: str, limit: int = 4096, *, exact: bool = False) -> list[str]:
    """Split text into chunks of at most limit UTF-16 units, preferring paragraph, line, then word breaks."""
    chunks = []
    start, length = 0, len(text)
    while start < length:
        used, index = 0, start
        while index < length:
            width = 1 if ord(text[index]) <= 0xFFFF else 2
            if used + width > limit:
                break
            used += width
            index += 1
        if index == length:
            chunks.append(text[start:])
            break
        if index == start:
            chunks.append(text[start:start + 1])
            start += 1
            continue
        cut = next_start = index
        if exact:
            for sep in ("\n\n", "\n", " ", "\t"):
                if (pos := text.rfind(sep, start, index)) != -1:
                    cut = next_start = pos + len(sep)
                    break
        else:
            if text[index - 1:index + 1] == "\n\n" and index - 1 > start:
                cut, next_start = index - 1, index + 1
            elif text[index:index + 2] == "\n\n":
                cut, next_start = index, index + 2
            elif (pos := text.rfind("\n\n", start, index)) > start:
                cut, next_start = pos, pos + 2
            elif text[index] == "\n":
                cut, next_start = index, index + 1
            elif (pos := text.rfind("\n", start, index)) > start:
                cut, next_start = pos, pos + 1
            elif text[index] in (" ", "\t"):
                cut, next_start = index, index + 1
            elif (pos := max(text.rfind(" ", start, index), text.rfind("\t", start, index))) > start:
                cut, next_start = pos, pos + 1
        chunks.append(text[start:cut])
        start = next_start
    return chunks


def strip_markdown(text: str) -> str:
    """Messages go out as plain text, so drop invisible characters and the model's Markdown marks."""
    text = "".join(char for char in text if not is_invisible(char))
    text = re.sub(r"\*\*(\S(?:.*?\S)?)\*\*", r"\1", text)
    return re.sub(r"(?m)^#{1,6} +", "", text)


async def _send_notes(query: str, agent: Agent, scheduler: "Scheduler", send: Send, channel: str) -> None:
    notes = next((connector for connector in scheduler.connectors if isinstance(connector, NotesConnector)), None)
    if notes is None:
        await send("Notes are not set up yet.")
        return
    list_name = f"notes:{channel}" if channel else "notes"
    if re.fullmatch(r"[0-9]+", query):
        paths = agent.memory.numbered_list(list_name)
        position = int(query) if len(query) <= 18 else 0
        if not 1 <= position <= len(paths):
            await send("No note with that number. Send /notes to see the list.")
            return
        try:
            note = await notes.read_note(paths[position - 1], literal=True)
        except (OSError, ValueError):
            await send("That note is unavailable. Send /notes to refresh the list.")
            return
        chunks = split_message(note, SIGNAL_MESSAGE_LIMIT)
        if len(chunks) > 1:
            suffix = "\n[truncated]"
            note = split_message(chunks[0], SIGNAL_MESSAGE_LIMIT - len(suffix))[0] + suffix
        await send(note)
        return
    try:
        matches = await notes.find_notes(query, limit=15) if query else await notes.recent_notes()
    except OSError:
        await send("The notes vault is unavailable.")
        return
    lines = []
    for number, match in enumerate(matches, 1):
        title = " ".join(match.path.removesuffix(".md").split())
        parts = split_message(title, 100)
        if len(parts) > 1:
            title = parts[0] + "…"
        lines.append(f"{number}. {title} ({match.modified})")
    if await send("\n".join(lines) or ("No matching notes." if query else "No notes yet.")) is not False:
        agent.memory.save_numbered_list(list_name, [match.path for match in matches])


async def resolve_approval(agent: Agent, decision: str, action_id: str) -> str | None:
    action = agent.memory.pending_mail_action(action_id) if decision == "approve" else None
    result = await agent.resolve_action(decision, action_id)
    if action and (feedback := approved_feedback(action, result, low_folder=agent.settings.low_folder)):
        ref, owner_action = feedback
        source = agent._tool_source.get(action[0], "email") if hasattr(agent, "_tool_source") else "email"
        agent.memory.record_correction(source, ref, owner_action)
    return result


def _edit_distance(left: str, right: str) -> int:
    previous = list(range(len(right) + 1))
    for i, a in enumerate(left, 1):
        current = [i]
        for j, b in enumerate(right, 1):
            current.append(min(previous[j] + 1, current[-1] + 1, previous[j - 1] + (a != b)))
        previous = current
    return previous[-1]


def parse_command(word: str) -> str:
    command = word.partition("@")[0].lower()
    if not command.startswith("/") or command in COMMANDS:
        return command
    matches = [known for known in COMMANDS
               if abs(len(command) - len(known)) <= 2 and _edit_distance(command, known) <= 2]
    return matches[0] if len(matches) == 1 else command


async def dispatch(text: str, quoted: str, agent: Agent, scheduler: "Scheduler",
                   send: Send, send_approval: SendApproval, *, update_age: float | None = None,
                   channel: str = "", quote_id: int | str | None = None, quote_timestamp: int | str | None = None,
                   send_reply: Callable[[Reply], Awaitable[None]] | None = None,
                   send_feedback: Send | None = None, transport: Transport | None = None) -> None:
    """Handle one owner message: a slash command, an ignore reply, or a chat turn."""
    from .scheduler import checkin_bare, checkin_pairs, looks_like_request

    words = text.split()
    if not words:
        return
    command = parse_command(words[0])
    if command != words[0].partition("@")[0].lower():
        text = re.sub(r"^\s*\S+", command, text, count=1)
    send_feedback = send_feedback or send
    if command in ("/start", "/help"):
        await send(HELP)
        return
    if command == "/inbox":
        await scheduler.send_inbox(send, channel=channel)
        return
    if command == "/notes":
        await _send_notes(text.split(None, 1)[1].strip() if len(words) > 1 else "", agent, scheduler, send, channel)
        return
    if command == "/accuracy":
        await send(accuracy_text(scheduler.memory, scheduler.now().timestamp()))
        return
    if command in ("/good", "/bad"):
        replies = agent.memory.numbered_list(REPLY_MESSAGES) or {}
        timestamp = str(quote_timestamp) if quote_timestamp is not None or quoted else next(reversed(replies), "")
        if timestamp not in replies:
            await send_feedback("I couldn't find that Hausvogt reply to rate.")
            return
        note = text.split(None, 1)[1].strip() if len(words) > 1 else ""
        agent.memory.record_reply_feedback(int(timestamp), scheduler.now().timestamp(), command == "/good",
                                           replies[timestamp]["owner_request"], note)
        await send_feedback("Rated and lesson saved." if note else "Rated.")
        return
    if command == "/feedback":
        memory = agent.memory
        if len(words) == 1:
            now = scheduler.now().timestamp()
            lines = []
            for days in (7, 30):
                good, bad = memory.reply_feedback_counts(now - days * 86400, now)
                lines.append(f"Last {days} days: 👍 {good} · 👎 {bad}")
            lines.append("\nRecent 👎")
            recent = memory.recent_negative_feedback()
            for row in recent:
                request = clip(" ".join(row["owner_request"].split()), 120) or "(No owner request)"
                note = row["note"]
                lines.append(f"• {request}" + (f" — {note}" if note else ""))
            if not recent:
                lines.append("None yet.")
            lines.append("\nLessons")
            lines.extend(f"{n}. {row['note']}" for n, row in enumerate(memory.owner_lessons(), 1))
            if lines[-1] == "\nLessons":
                lines.append("None yet.")
            await send_feedback("\n".join(lines))
        elif len(words) == 3 and words[1].lower() == "forget" and re.fullmatch(r"[0-9]{1,18}", words[2]):
            # Lessons are numbered newest first, as /feedback lists them.
            lessons = memory.owner_lessons()
            position = int(words[2])
            removed = 1 <= position <= len(lessons) and memory.forget_owner_lesson(lessons[position - 1]["id"])
            await send_feedback("Lesson removed." if removed else "No lesson with that number.")
        else:
            await send_feedback("Use /feedback or /feedback forget N.")
        return
    if command == "/unsubscribe" and len(words) > 1 and words[1].lower() in ("draft", "low"):
        [snapshot_id] = scheduler.memory.numbered_list("unsubscribe") or [""]
        if not snapshot_id:
            await send("Send /unsubscribe first to see the list.")
        elif words[1].lower() == "draft":
            await send(await agent._draft_unsubscribes(snapshot_id))
        else:
            await send(await agent._file_unsubscribe_senders(snapshot_id))
        return
    if command == "/unsubscribe":
        if scheduler.missing_unsubscribe():
            await send("Looking up unsubscribe links in your mailbox. This can take a minute.")
            await scheduler.fill_unsubscribe_links()
        body, keyboard = scheduler.unsubscribe_text()
        await send(body, keyboard=keyboard)
        return
    if re.fullmatch(r"/?ignore\s+all[.!]?", text.strip(), re.IGNORECASE):
        await send(scheduler.ignore_numbers(None, channel=channel))
        return
    low = re.fullmatch(r"/?low(?:\s+priority)?\s+(all|-?\d+(?:[\s,]+-?\d+)*)[.!]?", text.strip(), re.IGNORECASE)
    if low:
        numbers = None if low[1].lower() == "all" else [int(number) for number in re.findall(r"-?\d+", low[1])]
        await send(await scheduler.low_numbers(numbers, channel=channel))
        return
    ignore = re.fullmatch(r"/?ignore\s+(-?\d+(?:[\s,]+-?\d+)*)[.!]?", text.strip(), re.IGNORECASE)
    if ignore:
        await send(scheduler.ignore_numbers([int(number) for number in re.findall(r"-?\d+", ignore[1])], channel=channel))
        return
    inline_quote = r'(?:"(.+)"|“(.+)”)'
    if not quoted:
        inline = re.fullmatch(inline_quote + r"\s+(\S.*)", text.strip(), re.DOTALL)
        if inline:
            question, answer = inline[1] or inline[2], inline[3]
            if (not answer.startswith("/")
                    and scheduler.is_top3_answer(question, inline=True, transport=transport)
                    and not looks_like_request(answer)):
                await scheduler.send_top3(answer, send)
                return
    action_first = re.fullmatch(
        r"(reply(?:\s+to)?|archive|ignore)\s+this\s+urgent\s+email:\s*" + inline_quote + r"[.!]?",
        text.strip(), re.IGNORECASE | re.DOTALL,
    )
    if action_first:
        mail_text = action_first[1].split()[0]
        mail_quote = action_first[2] or action_first[3]
    else:
        inline = re.fullmatch(
            r"(?:the urgent alert says:\s*)?" + inline_quote + r"\s+(/?[a-z]+[.!]?)",
            text.strip(), re.IGNORECASE | re.DOTALL,
        )
        mail_text = inline[3] if inline else text.strip()
        mail_quote = (inline[1] or inline[2]) if inline else quoted
    mail = re.fullmatch(r"/?(archive|reply|ignore)(?:\s+(-?\d+))?[.!]?", mail_text, re.IGNORECASE)
    if mail:
        verb = mail[1].lower()
        target = scheduler.mail_target(
            mail_quote, int(mail[2]) if mail[2] else None, channel=channel, transport=transport,
        )
        if isinstance(target, str):
            await send(target)
        elif verb != "ignore" and not scheduler.can_act_on_mail(target[0]):
            await send("Emails from this source cannot be archived or answered from here.")
        else:
            result = await (agent.mail_action(verb, target[1]) if target[0] == "email"
                            else agent.mail_action(verb, target[1], source=target[0]))
            if (verb == "reply" and isinstance(result, Reply)
                    or isinstance(result, str) and verb in {"archive", "ignore"}
                    and result.startswith({"archive": "Archived.", "ignore": "Ignored."}[verb])):
                scheduler.memory.record_correction(*target, verb, scheduler.now().timestamp())
            if isinstance(result, Reply):
                if send_reply:
                    await send_reply(result)
                else:
                    await send(result.text)
                for action in result.actions:
                    await send_approval(action)
            elif result:
                await send(result)
        return
    bulk_mail = re.fullmatch(r"/?(archive|reply)\s+all[.!]?", mail_text, re.IGNORECASE)
    if bulk_mail or (command in ("/archive", "/reply") and len(words) > 1 and words[1].rstrip(".!").lower() == "all"):
        verb = bulk_mail[1].lower() if bulk_mail else command[1:]
        if verb == "archive":
            await send("Bulk /archive is not supported. Use /archive N for one email from the last list, "
                       "or /ignore all to clear the list.")
        else:
            await send("Bulk /reply is not supported. Use /reply N for one email from /inbox.")
        return
    if command in ("/archive", "/reply"):
        await send(f'Use {command} N with one number from /inbox, or quote an urgent alert and reply "{command[1:]}".')
        return
    if command == "/today":
        await send(await scheduler.today_text())
        return
    if command == "/note":
        # The owner's own words, so no approval is needed.
        body = text.split(None, 1)[1] if len(text.split(None, 1)) > 1 else ""
        tool = agent.tools.get("add_to_daily_note")
        if tool is None:
            await send("Notes are not set up yet.")
        elif not body.strip():
            await send("Send /note followed by the text to add.")
        else:
            try:
                await send(await tool.fn(text=body))
            except ValueError as exc:  # Such as "Today's daily note is full".
                await send(str(exc))
        return
    if command == "/style":
        await send(agent.style.summary())
        return
    if command == "/todos":
        await send(agent.memory.todos_text(scheduler.now().date().isoformat()))
        return
    if command == "/top3":
        answer = text.split(None, 1)[1] if len(text.split(None, 1)) > 1 else ""
        if answer:
            await scheduler.send_top3(answer, send, replace=True)
        else:
            await scheduler.send_top3_question(send)
        return
    if command == "/checkin" and len(words) == 1:
        await scheduler.send_checkin(send)
        return
    checkin_arg = text.split(None, 1)[1] if command == "/checkin" else text
    pairs = checkin_pairs(checkin_arg)
    if pairs:
        await send(scheduler.resolve_checkin(pairs, quoted=quoted, transport=transport))
        return
    if (bare := checkin_bare(checkin_arg)) and (command == "/checkin" or not text.strip().endswith("?")):
        reply = scheduler.resolve_bare_checkin(
            bare, quoted=quoted, explicit=(command == "/checkin"), transport=transport,
        )
        if reply is not None:
            await send(reply)
            return
    if command == "/checkin":
        await send('Use "done", "tomorrow", or "later" with item numbers, like "/checkin done 1, tomorrow 2".')
        return
    if command == "/brief":
        await scheduler.send_brief("morning", send, channel=channel)
        return
    if (not command.startswith("/")
            and (scheduler.is_top3_answer(quoted, transport=transport)
                 or (quote_id is not None and scheduler.is_top3_answer(quote_id, transport=transport)))
            and not looks_like_request(text)):
        await scheduler.send_top3(text, send)
        return
    t_start = time.monotonic()
    lock = getattr(agent, "chat_lock", None)
    t_lock = time.monotonic()
    if lock is not None and lock.locked():
        async with lock:
            pass
    lock_wait = time.monotonic() - t_lock
    timing: dict[str, float] = {}
    try:
        token = chat_timing.set(timing)
        try:
            reply = await agent.chat(text, quoted)
        finally:
            chat_timing.reset(token)
        if send_reply:
            await send_reply(reply)
        else:
            await send(reply.text)
        for action in reply.actions:
            await send_approval(action)
    finally:
        total = time.monotonic() - t_start
        age_str = f"{update_age:.3f}s" if update_age is not None else "n/a"
        post_str = f"{timing['first_post'] - t_start:.3f}s" if "first_post" in timing else "n/a"
        log.info(
            "Chat turn timing: update_age=%s lock_wait=%.3fs first_ollama_post=%s total=%.3fs",
            age_str, lock_wait, post_str, total,
        )
