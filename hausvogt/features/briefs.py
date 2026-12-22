"""Morning/evening briefs, calendar agendas, and event/reminder/urgent notifications."""

from __future__ import annotations

import json
import logging
from datetime import date, datetime, time, timedelta
from typing import TYPE_CHECKING

from ..llm import UNTRUSTED_RULE, clip, wrap_untrusted
from ..transport import Send
from . import delivered
from .inbox import MAIL_HINT, can_act_on_mail, inbox_line, inbox_lines, remember_push, save_inbox_list
from .triage import enqueue_mark_read

if TYPE_CHECKING:
    from ..scheduler import Scheduler

log = logging.getLogger("hausvogt.scheduler")

MAX_URGENT_PUSHES_PER_HOUR = 10
HOUR_SECONDS = 3600


def day_bounds(scheduler: "Scheduler", day: date) -> tuple[float, float]:
    """Return [start, end) UTC timestamps for a local calendar day."""
    tz = scheduler.settings.tz
    return (datetime.combine(day, time.min, tz).timestamp(),
            datetime.combine(day + timedelta(days=1), time.min, tz).timestamp())


async def day_events(scheduler: "Scheduler", day: date, after: float | None = None) -> list[str]:
    """List calendar events for a day across live calendar connectors and logged events."""
    # Calendars that can list a whole day are read directly; the poll only logs events
    # starting within 30 minutes. Other sources fall back to their logged events.
    listed, lines, warnings = set(), [], []
    for connector in scheduler.connectors:
        if hasattr(connector, "events_on"):
            try:
                events = await connector.events_on(day)
            except Exception as exc:
                log.warning("Listing %s events failed (%s)", connector.name, type(exc).__name__)
                warnings.append(f"Couldn't refresh {connector.name} calendar")
                continue
            listed.add(connector.name)
            for event in events:
                start = event["start"].astimezone(scheduler.settings.tz)
                end = event["end"].astimezone(scheduler.settings.tz)
                lines.append((start.timestamp(), end.timestamp(), event["all_day"], event["title"], start))
    for row in scheduler.memory.events(*day_bounds(scheduler, day)):
        if row["source"] not in listed:
            start = datetime.fromtimestamp(row["event_start"], scheduler.settings.tz)
            lines.append((row["event_start"], None, bool(row["all_day"]), row["title"], start))
    if after is not None:
        lines = [
            line for line in lines
            if line[2] or (line[1] > after if line[1] is not None else line[0] >= after)
        ]
    formatted = []
    for start_ts, _, all_day, title, start in sorted(lines, key=lambda line: (not line[2], line[0])):
        if all_day:
            label = "All day"
        elif after is not None and start_ts < after:
            label = "now"
        else:
            label = f"{start:%H:%M}"
        formatted.append(f"{label}  {title}")
    return formatted + warnings


async def assignments_due(scheduler: "Scheduler", now: datetime, days: int = 3) -> list[str]:
    """List assignments due within the next few days from supporting connectors."""
    end = datetime.combine(now.date() + timedelta(days=days + 1), time.min, scheduler.settings.tz)
    items = []
    for connector in scheduler.connectors:
        if not hasattr(connector, "assignments_between"):
            continue
        try:
            assignments = await connector.assignments_between(now, end)
        except Exception as exc:
            log.warning("Listing %s assignments failed (%s)", connector.name, type(exc).__name__)
            continue
        for item in assignments:
            due = item["due"].astimezone(scheduler.settings.tz)
            items.append((due.timestamp(), bool(item.get("all_day")), due, item["title"]))
    lines = []
    for _, all_day, due, title in sorted(items, key=lambda item: item[0]):
        when = f"{due:%a %b} {due.day}" if all_day else f"{due:%a %b} {due.day}, {due:%H:%M}"
        lines.append(f"{when} — {title}")
    return lines


async def today_text(scheduler: "Scheduler", now: datetime | None = None) -> str:
    """Format today's calendar agenda."""
    now = now or scheduler.now()
    return "\n".join(await day_events(scheduler, now.date())) or "No events today."


async def build_brief(scheduler: "Scheduler", kind: str, now: datetime, deferred, listed: list | None = None) -> str:
    """Render the morning brief or evening wrap."""
    evening = kind == "evening"
    day_end = day_bounds(scheduler, now.date())[1]
    # The last 24 hours, so mail that arrives after the evening wrap still reaches the next one.
    inbox_since = now.timestamp() - 86400
    events = await day_events(scheduler, now.date(), after=now.timestamp())
    deferred_ids = {(row["source"], row["item_id"]) for row in deferred}
    inbox_rows = [
        row for row in scheduler.memory.inbox(inbox_since, actionable=not evening)
        if (row["source"], row["item_id"]) not in deferred_ids
    ]
    shown = [] if listed is None else listed
    inbox = inbox_lines(scheduler, inbox_rows, numbered=True, listed=shown, fyi_limit=5, compact=True)
    focus = {row["id"] for row in scheduler.memory.focus(now.date().isoformat())}
    due = {row["id"] for row in scheduler.memory.todos(day_end)}
    todos = [("🎯 " if row["id"] in focus else "") + scheduler.memory.todo_line(row)
             for row in scheduler.memory.todos() if row["category"] == "urgent" or row["id"] in due | focus]
    inbox_label = "📬 Inbox" if evening else "📬 Urgent and needs reply"
    sections = {"📅 Rest of today" if evening else "📅 Calendar today": events}
    if evening:
        sections["📅 Tomorrow"] = await day_events(scheduler, now.date() + timedelta(days=1))
    due_assignments = await assignments_due(scheduler, now)
    if due_assignments:
        sections["📚 Due in the next 3 days"] = due_assignments
    sections |= {inbox_label: inbox, "✅ Urgent todos and anything due today": todos}
    if deferred:
        sections["🔁 Urgent items held for this brief"] = [
            f"{index}. {inbox_line(scheduler, row, compact=True)}"
            for index, row in enumerate(deferred, len(shown) + 1)
        ]
        shown.extend(deferred)
    heading = f"{'🌙 Evening wrap' if evening else '🌅 Morning brief'} — {now:%A, %B %d}"
    # The code lays out every section; the model only adds a short overview on top.
    overview = ""
    try:
        overview_inbox = inbox_lines(scheduler, [
            row for row in inbox_rows if row["category"] in ("urgent", "needs_reply")
        ])
        overview = clip(" ".join((await scheduler.agent.llm.complete(
            f"{UNTRUSTED_RULE} "
            "Use only the given calendar, inbox, and todos. Mention only things still ahead, never events "
            "that already happened, and skip FYI items. Preserve times and do not invent details. "
            f"In one or two plain sentences without Markdown, tell the owner what matters most "
            f"{'tonight and tomorrow' if evening else 'today'}.\n"
            f"Local time now: {now:%A %Y-%m-%d %H:%M}.",
            wrap_untrusted(json.dumps(sections | {inbox_label: overview_inbox}, ensure_ascii=False)),
            max_tokens=160,
        )).split()), 400)
    except Exception as exc:
        log.info("Brief overview unavailable (%s)", type(exc).__name__)
    blocks = [heading] + ([overview] if overview else [])
    for label, lines in sections.items():
        if label in (inbox_label, "🔁 Urgent items held for this brief"):
            body = "\n\n".join(lines)
        else:
            body = "\n".join(f"• {line}" for line in lines)
        blocks.append(f"{label}\n{body or 'Nothing'}")
    return "\n\n".join(blocks)


async def send_brief(scheduler: "Scheduler", kind: str, send: Send, now: datetime | None = None,
                     *, channel: str = "") -> bool:
    """Send a brief, mark deferred urgent items as briefed, and queue mark-read."""
    async with scheduler.brief_lock:
        deferred = scheduler.memory.deferred_urgent()
        listed = []
        text = await build_brief(scheduler, kind, now or scheduler.now(), deferred, listed)
        async with scheduler.inbox_lock:
            fanout = getattr(send, "send_with_channels", None)
            if fanout is not None and not channel:
                result, channels = await fanout(text)
            else:
                result, channels = await send(text), [channel]
            if not delivered(result):
                return False
            for recipient in channels:
                save_inbox_list(scheduler, listed, recipient)
        scheduler.memory.mark_deferred_briefed(deferred)
        enqueue_mark_read(scheduler, listed)
        return True


async def notify(scheduler: "Scheduler", send: Send, now: datetime | None) -> None:
    """Deliver due reminders, upcoming event pings, and urgent mail pushes."""
    clock = scheduler.now if now is None else lambda: now
    now = now or scheduler.now()
    timestamp = now.timestamp()
    for row in scheduler.memory.due_reminders(timestamp):
        if delivered(await send(f"Reminder — {row['text']}")):
            scheduler.memory.reminder_sent(row["id"])
    for row in scheduler.memory.events(timestamp, timestamp + 15 * 60 + 0.001):
        if row["all_day"] or row["event_start"] <= timestamp:
            continue
        notice = json.dumps(["event", row["source"], row["item_id"], row["event_start"]])
        if scheduler.memory.noticed(notice):
            continue
        connector = next((c for c in scheduler.connectors if c.name == row["source"]), None)
        events_on = getattr(connector, "events_on", None)
        if events_on is not None:
            day = datetime.fromtimestamp(row["event_start"], scheduler.settings.tz).date()
            try:
                events = await events_on(day)
            except Exception as exc:
                log.warning("Checking %s calendar reminder failed (%s)", row["source"], type(exc).__name__)
            else:
                # A feed that couldn't be read says nothing about cancellations, so only a full read suppresses.
                complete = getattr(connector, "all_feeds_read", lambda: True)()
                if complete and not any(
                    event["id"] == row["item_id"] if event.get("id") else
                    event["title"] == row["title"] and event["start"].timestamp() == row["event_start"]
                    for event in events
                ):
                    scheduler.memory.mark_notice(notice)
                    continue
        start = datetime.fromtimestamp(row["event_start"], scheduler.settings.tz)
        label = "All day" if row["all_day"] else f"{start:%H:%M}"
        if delivered(await send(f"Upcoming calendar event\n{label}  {row['title']}")):
            scheduler.memory.mark_notice(notice)
    for row in scheduler.memory.unpushed_urgent():
        current = clock()
        if scheduler.is_quiet(current.time()):
            break
        if scheduler.memory.count_urgent_pushes_since(current.timestamp() - HOUR_SECONDS) >= MAX_URGENT_PUSHES_PER_HOUR:
            scheduler.memory.defer_urgent()
            break
        if can_act_on_mail(scheduler, row["source"]):
            text = inbox_line(scheduler, row) + MAIL_HINT
            sent = delivered(await send(text))
            if sent:
                remember_push(scheduler, text, row["source"], row["item_id"])
        else:
            sent = delivered(await send(inbox_line(scheduler, row)))
        if sent:
            scheduler.memory.mark_pushed(row["source"], row["item_id"], clock().timestamp())
            enqueue_mark_read(scheduler, [row])
