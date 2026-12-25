"""Inbox listing, urgent push memory, and ignore/low-priority/mail-action targeting."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from ..connectors.email import parsed_address
from ..learning import sender_identity
from ..llm import clip
from ..memory import mail_body_digest
from ..transport import Send, Transport, quote_matches, strip_markdown
from . import delivered
from .triage import enqueue_mark_read

if TYPE_CHECKING:
    from ..scheduler import Scheduler

# Urgent mail arrives without buttons, so the push says how to act on it by quoting it.
MAIL_HINT = "\nQuote this and reply \"archive\", \"reply\" or \"ignore\"."
PUSH_MEMORY = 30
CATEGORY_ICONS = {"urgent": "🔴", "needs_reply": "🟡", "fyi": "🔵", "low": "🔕"}
CATEGORY_ORDER = {"urgent": 0, "needs_reply": 1, "low": 2, "fyi": 3}


def is_mail_source(scheduler: "Scheduler", source: str) -> bool:
    """Return whether source is a mail connector."""
    connector = scheduler._connector(source)
    if connector is not None:
        return bool(getattr(connector, "is_mail", False))
    mail_sources = getattr(scheduler.memory, "mail_sources", ("email", "outlook"))
    return source in mail_sources


def can_act_on_mail(scheduler: "Scheduler", source: str) -> bool:
    """Return whether Hausvogt can archive or draft replies for this mail source."""
    connector = scheduler._connector(source)
    if connector is not None:
        return bool(getattr(connector, "is_mail", False)) and connector.name != "outlook"
    return source == "email"


def inbox_line(scheduler: "Scheduler", row, *, compact: bool = False) -> str:
    """Format one triaged inbox item for display."""
    icon = CATEGORY_ICONS.get(row["category"], "•")
    label = "FYI" if row["category"] == "fyi" else row["category"].replace("_", " ").capitalize()
    summary = short_summary(row["summary"]) if compact else row["summary"]
    lines = [f"{icon} {label}: {summary}"]
    if row["suggested_action"]:
        lines.append(f"→ {row['suggested_action']}")
    sender = row["sender"] or ("unavailable" if is_mail_source(scheduler, row["source"]) else "")
    sent = ""
    if row["sent"] is not None:
        when = datetime.fromtimestamp(row["sent"], scheduler.settings.tz)
        sent = f"{when:%b} {when.day}" + (f", {when.year}" if when.year != scheduler.now().year else f", {when:%H:%M}")
    if sender or sent:
        lines.append(" · ".join(part for part in (sender and f"From: {sender}", sent and f"Sent {sent}") if part))
    return "\n".join(lines)


def is_low(scheduler: "Scheduler", row) -> bool:
    """Return whether a row should be grouped under low-priority mail."""
    # FYI mail with a List-Unsubscribe header is bulk mail (ads, newsletters), unless the owner keeps the sender.
    failed = row["triage_failed"] if "triage_failed" in row.keys() else 0
    bulk = row["category"] == "low" or row["filed"] or (row["category"] == "fyi" and row["unsubscribe"] and not failed)
    return bool(bulk and scheduler.memory.sender_rule(row["sender"]) != "keep")


def short_summary(summary: str, limit: int = 140) -> str:
    """Fit a mail summary on one line with an inline ellipsis."""
    suffix = "\n[truncated]"
    text = " ".join(summary.removesuffix(suffix).split())
    if len(text) < limit or (len(text) == limit and not summary.endswith(suffix)):
        return text + ("…" if summary.endswith(suffix) else "")
    prefix = text[:limit - 1]
    if not text[limit - 1].isspace():
        prefix = prefix.rpartition(" ")[0]
    return prefix.rstrip() + "…"


def fyi_line(row) -> str:
    """Format a compact one-line FYI summary."""
    sender = row["sender"].partition(",")[0]
    from_header, separator, _ = row["summary"].partition(": ")
    repeated = separator and parsed_address(from_header).casefold() == sender.casefold()
    return f"🔵 {short_summary(row['summary'])}" + (f" ({sender})" if sender and not repeated else "")


def inbox_lines(scheduler: "Scheduler", rows, limit: int | None = None, numbered: bool = False,
                listed: list | None = None, fyi_limit: int | None = None, *, compact: bool = False) -> list[str]:
    """Format inbox rows with FYI collapsing and low-priority summary counts."""
    low, visible = [], []
    for row in rows:
        (low if is_low(scheduler, row) else visible).append(row)
    visible.sort(key=lambda row: CATEGORY_ORDER.get(row["category"], len(CATEGORY_ORDER)))
    hidden_fyi = []
    if fyi_limit is not None:
        shown = []
        fyi_shown = 0
        for row in visible:
            has_room = limit is None or len(shown) < limit
            if row["category"] == "fyi":
                if not has_room or fyi_shown == fyi_limit:
                    hidden_fyi.append(row)
                    continue
                fyi_shown += 1
            if has_room:
                shown.append(row)
    else:
        shown = visible[:limit]
    if listed is not None:
        listed.extend(shown)
    lines = [fyi_line(row) if fyi_limit is not None and row["category"] == "fyi" else inbox_line(scheduler, row, compact=compact)
             for row in shown]
    if numbered:
        lines = [f"{index}. {line}" for index, line in enumerate(lines, 1)]
    if hidden_fyi:
        count = len(hidden_fyi)
        more = f"🔵 {count} more FYI email{'' if count == 1 else 's'}"
        lines.append(more + " not listed. Check /inbox after handling the listed emails.")
    if low:
        domains = {}
        for row in low:
            domain = sender_identity(row["sender"])[1] or "unknown sender"
            domains[domain] = domains.get(domain, 0) + 1
        top = ", ".join(f"{domain} {count}" for domain, count in
                        sorted(domains.items(), key=lambda pair: (-pair[1], pair[0]))[:3])
        filed = sum(bool(row["filed"]) for row in low)
        line = f"🔕 {len(low)} low-priority email{'' if len(low) == 1 else 's'} not listed. Top: {top}."
        if filed:
            line += f" {filed} filed to {scheduler.settings.low_folder_name}."
        lines.append(line)
    return lines


def inbox_list_name(channel: str = "") -> str:
    """Return the numbered-list key for a channel's latest inbox list."""
    return f"inbox:{channel}" if channel else "inbox"


def inbox_text(scheduler: "Scheduler", now: datetime | None = None, listed: list | None = None) -> str:
    """Render the /inbox summary text."""
    now = now or scheduler.now()
    # Urgent and needs-reply from the past week; FYI only from the last day, since it goes stale.
    fyi_since = now.timestamp() - 86400
    rows = scheduler.memory.inbox((now - timedelta(days=7)).timestamp(), fyi_since=fyi_since)
    shown = [] if listed is None else listed
    lines = inbox_lines(scheduler, rows, 20, numbered=True, listed=shown, fyi_limit=5)
    if shown:
        lines.append("Reply \"ignore 2\", \"ignore 1 3\", or \"ignore all\" to stop hearing about those emails. \"low all\" also files future mail from those senders.")
    return "\n\n".join(lines) or "No recent inbox items."


def save_inbox_list(scheduler: "Scheduler", listed, channel: str) -> None:
    """Remember the displayed order using the existing inbox snapshot format."""
    targets = [(row["source"], row["item_id"]) for row in listed]
    scheduler.memory.save_numbered_list(inbox_list_name(channel), [targets, []])


async def send_inbox(scheduler: "Scheduler", send: Send, channel: str = "") -> None:
    """Send /inbox, save the numbered list for follow-up commands, and mark shown items read."""
    async with scheduler.inbox_lock:
        listed = []
        if not delivered(await send(inbox_text(scheduler, listed=listed))):
            return
        save_inbox_list(scheduler, listed, channel)
        enqueue_mark_read(scheduler, listed)


def remember_push(scheduler: "Scheduler", text: str, source: str, item_id: str) -> None:
    """Remember an urgent push by its text, so a reply quoting it can act on that email."""
    pushes = [entry for entry in scheduler.memory.numbered_list("pushes") if entry[2] != item_id]
    pushes.append([strip_markdown(text).strip(), source, item_id])
    scheduler.memory.save_numbered_list("pushes", pushes[-PUSH_MEMORY:])


def inbox_range_error(size: int) -> str:
    if size == 1:
        return "The last list had 1 email. Use number 1."
    return f"The last list had {size} emails. Use numbers 1 to {size}."


def mail_target(scheduler: "Scheduler", quoted: str, number: int | None, channel: str = "",
                *, transport: Transport | None = None) -> tuple[str, str] | str:
    """Resolve a mail command against the last numbered list or remembered urgent pushes."""
    listed, _ = scheduler.memory.numbered_list(inbox_list_name(channel)) or ([], [])
    if number is not None:
        if not listed:
            return "Send /inbox first, then use a number from it."
        if not 1 <= number <= len(listed):
            return inbox_range_error(len(listed))
        return tuple(listed[number - 1])
    body_digest = mail_body_digest(quoted)
    quoted = strip_markdown(quoted).strip()
    if quoted:
        matches = set()
        for text, source, item_id in scheduler.memory.numbered_list("pushes"):
            headline = text.partition("\n")[0].strip()
            summary = headline.partition(": ")[2].strip()
            if quoted in (text, headline, summary) or quote_matches(transport, text, quoted, min_prefix=40):
                matches.add((source, item_id))
            elif body_digest:
                row = scheduler.memory.triage_row(source, item_id)
                if row is not None and body_digest == row["mail_body_digest"]:
                    matches.add((source, item_id))
        for index, (source, item_id) in enumerate(listed, 1):
            row = scheduler.memory.triage_row(source, item_id)
            if row is None:
                continue
            if body_digest and body_digest == row["mail_body_digest"]:
                matches.add((source, item_id))
                continue
            fyi = row["category"] == "fyi"
            summary = row["summary"]
            summaries = (summary, short_summary(summary), clip(summary, 140))
            if quoted in {strip_markdown(text).strip() for text in summaries}:
                matches.add((source, item_id))
            lines = [fyi_line(row)] if fyi else [inbox_line(scheduler, row), inbox_line(scheduler, row, compact=True)]
            for line in lines:
                line = strip_markdown(line).strip()
                headline = line.partition("\n")[0].strip()
                if quoted in (line, headline, f"{index}. {line}", f"{index}. {headline}"):
                    matches.add((source, item_id))
        if len(matches) == 1:
            return matches.pop()
        if matches:
            return 'That quote matches more than one email. Use its number from the last list, like "archive 2".'
    return 'Quote the urgent email\'s message or a summary from the last list, or use a number like "archive 2".'


def inbox_selection(scheduler: "Scheduler", numbers: list[int] | None, channel: str = "") -> tuple[set, int]:
    """Resolve 1-based list numbers, rejecting the selection if any number is invalid."""
    listed, _ = scheduler.memory.numbered_list(inbox_list_name(channel)) or ([], [])
    if numbers is not None and any(not 1 <= number <= len(listed) for number in numbers):
        return set(), len(listed)
    selected = listed if numbers is None else [listed[number - 1] for number in numbers]
    return {tuple(entry) for entry in selected}, len(listed)


def ignore_numbers(scheduler: "Scheduler", numbers: list[int] | None, channel: str = "", *, action: str = "ignore") -> str:
    """Ignore emails by number in the latest list, or every listed email for None."""
    picked, size = inbox_selection(scheduler, numbers, channel=channel)
    if not picked and not size:
        return "Send /inbox first, then ignore emails by their number."
    if not picked:
        return inbox_range_error(size)
    now = scheduler.now().timestamp()
    # "ignore all" clears the list without judging each sender, so it teaches nothing.
    learn = numbers is not None or action == "low"
    for source, item_id in picked:
        if scheduler.memory.ignore(source, item_id) and learn:
            scheduler.memory.record_correction(source, item_id, action, now)
    return f"Ignored {len(picked)} email{'' if len(picked) == 1 else 's'}. Hausvogt won't mention {'it' if len(picked) == 1 else 'them'} again."


async def low_numbers(scheduler: "Scheduler", numbers: list[int] | None, channel: str = "") -> str:
    """Like ignore_numbers, and also make each sender low priority so future mail from them is filed.
    Senders the owner marked keep are left alone; urgent mail is never filed whatever the rule."""
    before, _ = inbox_selection(scheduler, numbers, channel=channel)
    reply = ignore_numbers(scheduler, numbers, channel=channel, action="low")
    if not reply.startswith("Ignored"):
        return reply
    senders, kept, outlook = set(), set(), 0
    for source, item_id in before:
        row = scheduler.memory.triage_row(source, item_id)
        sender = (row["sender"] if row else "").strip().lower()
        connector = scheduler._connector(source)
        can_file = (hasattr(connector, "file_low") or connector.name == "email") if connector is not None else source == "email"
        if not can_file:
            outlook += source == "outlook"
            continue
        if not sender or "," in sender:
            continue
        if scheduler.memory.sender_rule(sender) == "keep":
            kept.add(sender)
        elif sender not in senders:
            senders.add(sender)
            await scheduler.memory.set_sender_rule(sender, "low")
    text = (f"{reply} {len(senders)} sender{'' if len(senders) == 1 else 's'} set to low priority, "
            f"so their new mail goes to {scheduler.settings.low_folder_name} (urgent mail still reaches you).")
    if kept:
        text += f" Left {', '.join(sorted(kept))} alone because you marked {'it' if len(kept) == 1 else 'them'} keep."
    if outlook:
        text += " Outlook senders can't be filed automatically, so those emails were only ignored."
    return text
