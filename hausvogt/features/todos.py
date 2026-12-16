"""Daily top-3 priorities and evening check-in workflows."""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from ..agent import CARRIED_TODAY, CHECKIN_LOG, full_top3
from ..transport import Send, Transport, quote_matches, strip_markdown
from . import delivered

if TYPE_CHECKING:
    from ..scheduler import Scheduler

log = logging.getLogger("hausvogt.scheduler")

_REQUEST = re.compile(r"^(?:find|show|search|look|what|when|where|who|why|how|can|could|would|will|is|are|do|does|"
                      r"did|check|read|tell|list|draft|reply|remind|add|open|summari[sz]e|please)\b", re.I)

CHECKIN_HEADING = "🎯 Check-in on today's top "
CHECKIN_WORDS = {"done": "done", "tomorrow": "tomorrow", "later": "later", "longer": "later"}


def top3_entries(text: str) -> list[str]:
    """Split an answer like "1. thesis, gym, and #4" into entries, dropping list numbering and bullets.
    "and" alone doesn't split, so "Call Mom and Dad" stays one entry."""
    entries = []
    for part in re.split(r"[\n,;]+", text):
        part = re.sub(r"^\s*(?:\d+[.)]|[-•*])\s*", "", part).strip().rstrip(".")
        part = re.sub(r"^and\s+", "", part, flags=re.IGNORECASE)
        if part:
            entries.append(part[:200])
    return entries


def looks_like_request(text: str) -> bool:
    """A question or instruction for Hausvogt, not a list of priorities."""
    text = text.strip()
    # A comma- or line-separated list is an answer even when a pick starts with a verb ("Read ch. 4, gym").
    return text.endswith("?") or (len(top3_entries(text)) < 2 and bool(_REQUEST.match(text)))


def checkin_pairs(text: str) -> list[tuple[str, int]] | None:
    """Parse "done 1 3, tomorrow 2" into (outcome, number) pairs, or None when it isn't a check-in reply."""
    tokens = re.findall(r"[a-z]+|\d+", text.lower())
    if not tokens or tokens[0] not in CHECKIN_WORDS:
        return None
    pairs, outcome = [], None
    for token in tokens:
        if token.isdigit():
            if outcome is None:
                return None
            pairs.append((outcome, int(token)))
        elif token in CHECKIN_WORDS:
            outcome = CHECKIN_WORDS[token]
        elif token not in ("and", "term"):
            return None
    return pairs or None


def checkin_bare(text: str) -> str | None:
    """Parse a bare check-in word like "later" or "done" when no item number was given."""
    tokens = re.findall(r"[a-z]+|\d+", text.lower())
    if tokens in (["done"], ["tomorrow"], ["later"], ["longer"], ["longer", "term"]):
        return CHECKIN_WORDS[tokens[0]]
    return None


def log_daily(scheduler: "Scheduler", now: datetime, lines: list[str]) -> None:
    """Record the owner's own top 3 and check-ins in today's note. Best effort, in the background."""
    notes = next((connector for connector in scheduler.connectors if hasattr(connector, "log_daily")), None)
    if notes is None or not lines:
        return

    async def write():
        try:
            await notes.log_daily(lines, now)
        except Exception as exc:
            log.warning("Daily note update failed (%s)", type(exc).__name__)

    task = asyncio.get_running_loop().create_task(write())
    scheduler._background.add(task)
    task.add_done_callback(scheduler._background.discard)


def top3_heading(now: datetime) -> str:
    """Format the heading for today's top-3 prompt."""
    return f"🎯 What are your top 3 things to get done today?\n{now:%A, %B} {now.day}"


def top3_question(scheduler: "Scheduler", now: datetime) -> str:
    """Build the morning top-3 prompt including any carried-over items."""
    carried = scheduler.memory.focus(now.date().isoformat())
    text = top3_heading(now)
    if carried:
        text += "\nCarried over from yesterday:\n" + "\n".join(f"• {scheduler.memory.todo_line(row)}" for row in carried)
    return text + ("\n\nQuote this message in your reply, or use /top3 followed by your picks. Separate picks "
                   "with commas or new lines. Use u1 or l2 for a todo from /todos. Reply \"skip\" to pass.")


async def send_top3_question(scheduler: "Scheduler", send: Send, now: datetime | None = None) -> bool:
    """Send the morning top-3 prompt and record its text and transport message IDs."""
    now = now or scheduler.now()
    prompt = top3_question(scheduler, now)
    delivery = await send(prompt)
    if not delivered(delivery):
        return False
    day = now.date().isoformat()
    snapshot = scheduler.memory.numbered_list("top3-question")
    matches = snapshot[1:] if snapshot[:1] == [day] else []
    # Keep both the displayed text and any transport message IDs that can identify it.
    message_ids = delivery if isinstance(delivery, list) else []
    updated = [day, *dict.fromkeys([*matches, strip_markdown(prompt), *message_ids])]
    if updated != snapshot:
        scheduler.memory.save_numbered_list("top3-question", updated)
    return True


def remember_focus_message(scheduler: "Scheduler", message: str, rows, day: str = "") -> None:
    """Remember which todos a sent top 3 or check-in listed, so a later quote of it means those todos."""
    sent = scheduler.memory.numbered_list("focus-messages")
    sent = [entry for entry in sent if entry[0] != strip_markdown(message).strip()]
    sent.append([strip_markdown(message).strip(), [row["id"] for row in rows], day])
    scheduler.memory.save_numbered_list("focus-messages", sent[-20:])


def quoted_focus_target(scheduler: "Scheduler", quoted: str,
                        *, transport: Transport | None = None) -> tuple[list[int] | None, str]:
    """Match a quoted top-3 or check-in message back to its todo IDs and day."""
    quoted = strip_markdown(quoted).strip()
    if not quoted:
        return None, ""
    for entry in reversed(scheduler.memory.numbered_list("focus-messages")):
        text, ids = entry[0], entry[1]
        msg_day = entry[2] if len(entry) > 2 else ""
        if quote_matches(transport, text, quoted, min_prefix=30):
            return ids, msg_day
    return None, ""


async def send_top3(scheduler: "Scheduler", text: str, send: Send,
                    now: datetime | None = None, replace: bool = False) -> None:
    """Save the owner's top-3 picks and send confirmation."""
    now = now or scheduler.now()
    day = now.date().isoformat()
    if text.strip().lower().rstrip(".!") in ("skip", "none", "nothing", "pass", "no"):
        await send("Okay, no top 3 today.")
        return
    entries = top3_entries(text)[:3]
    if not entries:
        await send("Send your top 3 like: thesis draft, gym, u1")
        return
    missing: list[str] = []
    rows = scheduler.memory.set_focus(day, entries, replace, missing=missing)
    if not rows and missing:
        await send(f"Couldn't find {', '.join(missing)} in /todos. Send /todos to see the numbers.")
        return
    log_daily(scheduler, now, [f"🎯 Top {len(rows)}: " + "; ".join(row["text"] for row in rows)])
    lines = "\n".join(f"{index}. {scheduler.memory.todo_line(row)}" for index, row in enumerate(rows, 1))
    note = (f"Note: {', '.join(missing)} {'was' if len(missing) == 1 else 'were'} not found in /todos.\n\n"
            if missing else "")
    message = (f"🎯 Today's top {len(rows)}:\n{lines}\n\n{note}"
               "I'll check in on these at the evening wrap. /top3 changes them.")
    await send(message)
    scheduler.memory.save_numbered_list("focus", [day, [row["id"] for row in rows]])
    remember_focus_message(scheduler, message, rows, day)


def is_top3_answer(scheduler: "Scheduler", quoted: str | int, now: datetime | None = None,
                   *, inline: bool = False, transport: Transport | None = None) -> bool:
    """Match a quote to any top 3 prompt delivered today."""
    if isinstance(quoted, str):
        quoted = quoted.strip()
    if not quoted:
        return False
    now = now or scheduler.now()
    day = now.date().isoformat()
    snapshot = scheduler.memory.numbered_list("top3-question")
    if snapshot[:1] != [day]:
        return False
    matches = snapshot[1:]
    if not isinstance(quoted, str):
        return quoted in matches
    heading = top3_heading(now)
    question = heading.splitlines()[0]
    # An inline quote can contain just the question. Transport quotes still need the date.
    if inline and quoted in (question, question.removeprefix("🎯 ")):
        quoted = heading
    return quoted in matches or (quoted.startswith(heading) and any(
        isinstance(prompt, str) and quote_matches(transport, prompt, quoted) for prompt in matches
    ))


async def send_checkin(scheduler: "Scheduler", send: Send, now: datetime | None = None) -> bool:
    """Send the evening check-in prompt for today's top-3 items."""
    now = now or scheduler.now()
    day = now.date().isoformat()
    rows = scheduler.memory.focus(day)
    if rows:
        lines = "\n".join(f"{index}. {scheduler.memory.todo_line(row)}" for index, row in enumerate(rows, 1))
        hint = (
            'Reply "done", "tomorrow", or "later" (moves it to Longer term).'
            if len(rows) == 1 else
            'Reply like "done 1 3, tomorrow 2" ("later" with a number moves one to Longer term).'
        )
        prompt = f"{CHECKIN_HEADING}{len(rows)}:\n{lines}\n\n{hint}"
        delivered_ok = delivered(await send(prompt))
    else:
        delivered_ok = delivered(await send("No top 3 set for today."))
    if delivered_ok:
        scheduler.memory.save_numbered_list("focus", [day, [row["id"] for row in rows]])
        if rows:
            remember_focus_message(scheduler, prompt, rows, day)
    return delivered_ok


def _checkin_target(scheduler: "Scheduler", quoted: str,
                    *, transport: Transport | None = None) -> tuple[list[int] | None, str | None] | None:
    """Resolve quoted check-in or top-3 rows; return None when legacy numbering is invalid."""
    rows, msg_day = quoted_focus_target(scheduler, quoted, transport=transport)
    if rows is None:
        # Messages sent before this change listed "N. #id".
        legacy = re.findall(r"^([1-9])\. #([0-9]{1,19}) ", quoted, re.MULTILINE)
        if legacy and any(int(number) != index for index, (number, _) in enumerate(legacy, 1)):
            return None
        rows = [int(todo_id) for _, todo_id in legacy] or None
    return rows, msg_day


def resolve_bare_checkin(scheduler: "Scheduler", outcome: str, now: datetime | None = None, *, quoted: str = "",
                         explicit: bool = False, transport: Transport | None = None) -> str | None:
    """Resolve a bare check-in word ('done', 'tomorrow', 'later') when one item is open."""
    now = now or scheduler.now()
    day = now.date().isoformat()
    refresh = "Send /checkin to get today's top 3 numbers."
    target = _checkin_target(scheduler, quoted, transport=transport)
    if target is None:
        return refresh
    rows, msg_day = target
    if rows:
        todos = {row["id"]: row for row in scheduler.memory.todos()}
        tomorrow = (now.date() + timedelta(days=1)).isoformat()
        yesterday = (now.date() - timedelta(days=1)).isoformat()
        early = now.time() < scheduler.settings.morning_brief
        open_numbers = [
            number for number, todo_id in enumerate(rows, 1)
            if (todo := todos.get(todo_id)) is not None and todo["focus_day"] is not None
            and (todo["focus_day"] == msg_day if msg_day else
                 todo["focus_day"] != (day if early and todo["focus_day"] == yesterday else tomorrow))
        ]
    else:
        date_shown, ids = scheduler.memory.numbered_list("focus") or ("", [])
        if date_shown != day:
            return refresh if explicit else None
        if not ids:
            return "No top 3 set for today. Send /top3 to set them." if explicit else None
        open_ids = {row["id"] for row in scheduler.memory.focus(day)}
        open_numbers = [number for number, todo_id in enumerate(ids, 1) if todo_id in open_ids]
        if not explicit and not open_numbers:
            return None
    if not open_numbers:
        return refresh
    if len(open_numbers) == 1:
        return resolve_checkin(scheduler, [(outcome, open_numbers[0])], now, quoted=quoted, transport=transport)
    return f'Which number? Reply like "{outcome} {open_numbers[0]}" (open: {", ".join(map(str, open_numbers))}).'


def resolve_checkin(scheduler: "Scheduler", pairs: list[tuple[str, int]], now: datetime | None = None,
                    *, quoted: str = "", transport: Transport | None = None) -> str:
    """Apply numbered check-in outcomes (done/tomorrow/later) to today's or quoted top-3 items."""
    now = now or scheduler.now()
    day = now.date().isoformat()
    refresh = "Send /checkin to get today's top 3 numbers."
    # A quoted check-in or top-3 message means the todos it listed, whatever day it was.
    target = _checkin_target(scheduler, quoted, transport=transport)
    if target is None:
        return refresh
    rows, _ = target
    if rows:
        ids = rows
        texts = {row["id"]: row["text"] for row in scheduler.memory.todos()}
        if any(not 1 <= number <= len(ids) for _, number in pairs):
            return refresh
    else:
        date_shown, ids = scheduler.memory.numbered_list("focus") or ("", [])
        if date_shown != day:
            return refresh
        if not ids:
            return "No top 3 set for today. Send /top3 to set them."
        texts = {row["id"]: row["text"] for row in scheduler.memory.focus(day)}
    tomorrow = (now.date() + timedelta(days=1)).isoformat()
    # Before the morning brief, "tomorrow" on last night's quoted check-in means today.
    yesterday = (now.date() - timedelta(days=1)).isoformat()
    early = now.time() < scheduler.settings.morning_brief
    focus_days = {row["id"]: row["focus_day"] for row in scheduler.memory.todos()} if rows else {}
    results = {"done": 0, "tomorrow": 0, "today": 0, "later": 0}
    logged, full = [], None
    for outcome, number in pairs:
        if not (1 <= number <= len(ids) and ids[number - 1] in texts):
            continue
        todo_id = ids[number - 1]
        target = day if early and focus_days.get(todo_id) == yesterday else tomorrow
        if scheduler.memory.resolve_focus(todo_id, outcome, target):
            to_today = outcome == "tomorrow" and target == day
            results["today" if to_today else outcome] += 1
            logged.append(f"{CARRIED_TODAY if to_today else CHECKIN_LOG[outcome]}: {texts.pop(todo_id)}")
        elif outcome == "tomorrow":
            planned = [row["id"] for row in scheduler.memory.focus(target)]
            in_a_top3 = not rows or focus_days.get(todo_id) is not None  # Longer-term todos stay put.
            if in_a_top3 and todo_id not in planned and len(planned) >= scheduler.memory.FOCUS_LIMIT:
                full = full_top3(target == day)
    log_daily(scheduler, now, logged)
    if not any(results.values()):
        return full or (refresh if rows else f"Use numbers from 1 to {len(ids)} from today's top 3.")
    parts = [f"{count} {label}" for label, count in (("done", results["done"]),
             ("carried to tomorrow", results["tomorrow"]), ("carried to today's top 3", results["today"]),
             ("moved to Longer term", results["later"])) if count]
    return "Got it: " + ", ".join(parts) + "." + (" " + full if full else "")
