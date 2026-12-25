"""Weekly low-priority sender unsubscribe list and header lookups."""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timedelta
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from ..learning import sender_identity

if TYPE_CHECKING:
    from ..scheduler import Scheduler

log = logging.getLogger("hausvogt.scheduler")

NO_UNSUBSCRIBE_TTL = timedelta(hours=24).total_seconds()


def unsubscribe_link(header: str) -> str:
    """The first https link in a List-Unsubscribe header, else the first mailto link."""
    mailto = ""
    for link in re.findall(r"<([^<>\s]{1,500})>", header):
        try:
            parts = urlsplit(link)
            if parts.scheme == "https" and parts.hostname and not parts.username:
                return link
            if parts.scheme == "mailto" and "@" in parts.path and not mailto:
                mailto = link
        except ValueError:
            continue
    return mailto


def missing_unsubscribe(scheduler: "Scheduler", now: datetime | None = None) -> list[str]:
    """Return low-priority senders from the last 7 days that lack a cached unsubscribe link."""
    now = now or scheduler.now()
    cutoff = now.timestamp() - NO_UNSUBSCRIBE_TTL
    scheduler._no_unsubscribe = {
        sender: seen_at for sender, seen_at in scheduler._no_unsubscribe.items() if seen_at > cutoff
    }
    return [row["sender"] for row in scheduler.memory.unsubscribe_senders((now - timedelta(days=7)).timestamp())
            if not row["unsubscribe"] and row["sender"] not in scheduler._no_unsubscribe and "," not in row["sender"]]


async def fill_unsubscribe_links(scheduler: "Scheduler", now: datetime | None = None) -> None:
    """Look up links for senders whose mail was triaged before links were saved. Headers only."""
    email = next((connector for connector in scheduler.connectors if hasattr(connector, "unsubscribe_header")), None)
    if email is None:
        return
    now = now or scheduler.now()
    limit = asyncio.Semaphore(3)

    async def look_up(sender: str):
        async with limit:
            try:
                link = unsubscribe_link(await email.unsubscribe_header(sender))
            except Exception as exc:
                log.warning("Unsubscribe lookup failed (%s)", type(exc).__name__)
                return
        if link:
            scheduler.memory.set_unsubscribe(sender, link)
        else:
            scheduler._no_unsubscribe[sender] = now.timestamp()

    await asyncio.gather(*(look_up(sender) for sender in missing_unsubscribe(scheduler, now)))


def unsubscribe_text(scheduler: "Scheduler", now: datetime | None = None) -> tuple[str, list | None]:
    """Build the weekly unsubscribe summary text and optional link-button keyboard."""
    now = now or scheduler.now()
    all_rows = scheduler.memory.unsubscribe_senders((now - timedelta(days=7)).timestamp(), limit=None)
    if not all_rows:
        return "No low-priority senders this week.", None
    rows = all_rows[:15]
    more = len(all_rows) - len(rows)
    lines = [
        "🔕 Low-priority senders this week. The links come from the emails, so open only ones from senders "
        "you recognize."
    ]
    buttons = []
    draft_by_email = False
    snapshot = []
    for row in rows:
        link, domain = unsubscribe_link(f"<{row['unsubscribe']}>"), sender_identity(row["sender"])[1]
        snapshot.append({"sender": row["sender"], "unsubscribe": link})
        if link.lower().startswith("https://"):
            how = "link below"
            host = (urlsplit(link).hostname or "").lower()
            base = ".".join(domain.split(".")[-2:])
            label = domain if host == base or host.endswith("." + base) else f"{domain} → {host}"
            buttons.append({"text": label[:60], "url": link})
        elif link:
            drafted = scheduler.memory.unsubscribe_drafted(row["sender"])
            how = f"by email ({urlsplit(link).path or link})" + (" — draft saved" if drafted else "")
            if not drafted:
                draft_by_email = True
        else:
            how = "no unsubscribe link found"
        lines.append(f"• {row['sender']} ({row['count']}): {how}")
    if more:
        lines.append(f"… and {more} more sender{'' if more == 1 else 's'} not shown.")
    snapshot_id = scheduler.memory.save_unsubscribe_snapshot(snapshot, now.timestamp())
    # "/unsubscribe draft" and "/unsubscribe low" act on the list shown last.
    scheduler.memory.save_numbered_list("unsubscribe", [snapshot_id])
    keyboard = [buttons[index:index + 2] for index in range(0, len(buttons), 2)] or None
    needs_low_rule = any(scheduler.memory.sender_rule(row["sender"]) not in ("keep", "low") for row in rows)
    if draft_by_email or needs_low_rule:
        lines.append("")
    if draft_by_email:
        lines.append("Reply /unsubscribe draft to save the by-email ones as drafts (you press Send).")
    if needs_low_rule:
        lines.append("Reply /unsubscribe low to file all of these senders as low priority.")
    return "\n".join(lines), keyboard
