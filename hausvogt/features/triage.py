"""Connector polling, rule-based triage overrides, low-priority filing, and mark-read."""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING

from ..agent import Triage
from ..connectors.base import Connector, Item
from ..connectors.email import EMAIL_CHANGED, _EmailChanged
from ..learning import sender_address, sender_identity
from ..llm import clip
from ..memory import local_datetime
from .unsubscribe import unsubscribe_link

if TYPE_CHECKING:
    from ..scheduler import Scheduler

log = logging.getLogger("hausvogt.scheduler")

MAX_TRIAGE_ATTEMPTS = 3
MAX_FILING_ATTEMPTS = 6  # Initial attempt plus five retries.


def _mark_batch_key(source: str, item_id: str) -> tuple[str, str, str]:
    parts = item_id.rsplit(":", 2)
    if len(parts) == 3 and parts[0] and parts[1].isdigit() and parts[2].isdigit():
        return (source, parts[0], parts[1])
    return (source, "", "")


def rule_category(item: Item, sender: str, unsubscribe: str, category: str, summary: str,
                  invite_sender: str = "") -> str:
    """Fixed corrections for mail the model reliably mislabels. Only demotes Proton's own reminders
    and Hausvogt's own invites, and promotes personal invitations; a possible injection is never promoted."""
    subject = str(item.meta.get("subject") or item.title or "").strip().lower()
    _, domain = sender_identity(sender)
    if invite_sender and sender.lower() == invite_sender.lower():
        # Hausvogt's own calendar invite, echoed back into the inbox. The owner asked for the event already.
        return "low"
    if subject.startswith("reminder:") and domain.startswith("calendar.proton.") and category != "urgent":
        # Hausvogt already pings the owner before each event, so Proton's reminder emails are noise.
        return "low"
    if (subject.startswith("invitation:") and category == "fyi" and not unsubscribe
            and "possible prompt injection" not in summary.lower()
            and sender.lower() != invite_sender.lower()):
        # A personal invitation asks for an RSVP. Hausvogt's own invites and bulk event mail are excluded.
        return "needs_reply"
    return category


def mail_timestamp(item: Item) -> float | None:
    """Parse an email's Date header into a UTC POSIX timestamp, or None."""
    value = item.meta.get("date")
    if not isinstance(value, str) or not value:
        return None
    try:
        try:
            instant = parsedate_to_datetime(value)
        except (ValueError, TypeError):
            instant = datetime.fromisoformat(value)
        return (instant if instant.tzinfo is not None else instant.replace(tzinfo=timezone.utc)).timestamp()
    except (ValueError, OverflowError):
        return None


def event_start(scheduler: "Scheduler", item: Item) -> tuple[float | None, bool]:
    """Extract (timestamp, all_day) from a calendar item's start metadata."""
    start = item.meta.get("start")
    if start is None:
        return None, False
    value = start.isoformat() if isinstance(start, date) else str(start)
    try:
        timestamp = local_datetime(value, scheduler.settings.tz).timestamp()
    except ValueError:
        log.warning("Ignoring invalid calendar start")
        return None, False
    return timestamp, len(value) == 10 or item.meta.get("all_day") is True


def should_file(scheduler: "Scheduler", category: str, sender: str, unsubscribe: str, triage_failed: bool) -> bool:
    """File bulk mail without asking: a reversible move into the owner's own folder, never a deletion.
    Newsletters carry List-Unsubscribe; personal mail does not. Owner rules override both ways."""
    rule = scheduler.memory.sender_rule(sender)
    if "," in sender or rule == "keep" or category == "urgent":
        return False
    if rule == "low":
        return True
    return not triage_failed and category == "low" and bool(unsubscribe)


async def file_pending(scheduler: "Scheduler", connector: Connector, item_id: str) -> None:
    """File a pending low-priority item via its connector under the filing lock."""
    source = connector.name
    async with scheduler.filing_lock:
        row = scheduler.memory.triage_row(source, item_id)
        if row is None or row["file_ref"] is None:
            return
        if not should_file(scheduler, row["category"], row["sender"], row["unsubscribe"], row["triage_failed"]):
            scheduler.memory.clear_pending_filing(source, item_id)
            return
        try:
            result = await connector.file_low(row["file_ref"])
        except _EmailChanged:
            result = EMAIL_CHANGED
        except Exception as exc:
            log.warning("Filing low-priority mail failed (%s)", type(exc).__name__)
            scheduler.memory.note_filing_failure(source, item_id, MAX_FILING_ATTEMPTS)
            return
        if result == EMAIL_CHANGED:
            scheduler.memory.clear_pending_filing(source, item_id)
        else:
            scheduler.memory.mark_filed(source, item_id)


async def process_pending(scheduler: "Scheduler", connector: Connector, *, exclude: set[str] | None = None) -> set[str]:
    """Triage pending items for a connector, applying bulk-skip and fixed category rules."""
    attempted: set[str] = set()
    bulk_skips = 0
    own_addresses = scheduler.settings.ignored_own_addresses
    for item, _attempts in scheduler.memory.pending_items(connector.name):
        if exclude and item.id in exclude:
            continue
        attempted.add(item.id)
        try:
            if scheduler.memory.seen(connector.name, item.id):
                scheduler.memory.clear_pending_item(connector.name, item.id)
                continue
            sender = sender_address(item)
            is_mail = getattr(connector, "is_mail", False)
            if is_mail and sender.casefold() in own_addresses:
                scheduler.memory.record_triage(
                    connector.name, item, Triage("low", "", ""), scheduler.now().timestamp(),
                    None, False, sender, sent=mail_timestamp(item), ignored=True,
                )
                continue
            start_ts, all_day = event_start(scheduler, item)
            unsubscribe = unsubscribe_link(str(item.meta.get("list_unsubscribe") or ""))
            sender_rule = scheduler.memory.sender_rule(sender)
            bulk_skip = bool(
                is_mail and start_ts is None and unsubscribe
                and sender and "," not in sender and sender_rule != "keep"
                and (sender_rule == "low" or scheduler.memory.sender_previously_ignored(sender))
            )
            if bulk_skip:
                subject = " ".join(str(item.meta.get("subject") or item.title).split()) or "Untitled item"
                result = Triage("low", clip(f"Bulk mail: {subject}", 500), "")
            else:
                try:
                    result = await scheduler.agent.triage(item)
                except Exception as exc:
                    log.warning("Triage failed for %s (%s)", connector.name, type(exc).__name__)
                    result = Triage("fyi", clip(" ".join(item.title.split()) or "Untitled item", 500), "", failed=True)
                sender_rule = scheduler.memory.sender_rule(sender)
            failed = getattr(result, "failed", False)
            model_category = None if failed or bulk_skip else result.category
            # Events are recorded at once so reminders and agendas work without the model; mail waits for a retry.
            if failed and start_ts is None:
                attempts = scheduler.memory.note_pending_attempt(connector.name, item.id)
                if attempts < MAX_TRIAGE_ATTEMPTS:
                    continue
            sent = mail_timestamp(item)
            if not failed and result.category == "fyi" and unsubscribe and sender_rule != "keep":
                # Mailing-list mail is never FYI: it's an ad or newsletter, so it's low and gets filed.
                result = replace(result, category="low")
            if not failed:
                fixed = rule_category(item, sender, unsubscribe, result.category, result.summary)
                if fixed != result.category and sender_rule != "keep":
                    result = replace(result, category=fixed)
            file_ref = None
            # Ignoring an earlier item does not authorize moving future mail.
            if (hasattr(connector, "file_low") and (not bulk_skip or sender_rule == "low")
                    and should_file(scheduler, result.category, sender, unsubscribe, failed)):
                ref = item.meta.get("ref") or item.id
                if isinstance(ref, str) and (
                    re.fullmatch(r".+:[1-9][0-9]*:[1-9][0-9]*", ref)
                    or (connector.name.startswith("mcp-") and bool(ref.strip()))
                ):
                    file_ref = ref
            if scheduler.memory.record_triage(
                connector.name, item, result, scheduler.now().timestamp(), start_ts, all_day, sender, unsubscribe,
                sent, triage_failed=failed, file_ref=file_ref, model_category=model_category,
            ):
                bulk_skips += int(bulk_skip)
                if file_ref:
                    await file_pending(scheduler, connector, item.id)
                scheduler.wake_notifications.set()
        except Exception as exc:
            log.warning("Skipping item from %s (%s)", connector.name, type(exc).__name__)
    if bulk_skips:
        log.info("Skipped model triage for %d bulk mail item(s)", bulk_skips)
    return attempted


async def drop_missing_inbox(scheduler: "Scheduler", connector: Connector, now: datetime | None = None) -> None:
    """Ignore items that have disappeared from the remote INBOX."""
    now = now or scheduler.now()
    rows = scheduler.memory.inbox((now - timedelta(days=7)).timestamp(), fyi_since=now.timestamp() - 86400)
    refs = [row["item_id"] for row in rows if row["source"] == connector.name]
    if not refs:
        return
    try:
        missing = await connector.missing_in_inbox(refs)
    except Exception as exc:
        log.warning("Checking INBOX state failed (%s)", type(exc).__name__)
        return
    for ref in missing:
        scheduler.memory.ignore(connector.name, ref)
        scheduler.memory.clear_pending_filing(connector.name, ref)


async def poll_connector(scheduler: "Scheduler", connector: Connector) -> None:
    """Poll one connector, stage and triage new items, and drop missing inbox items."""
    if hasattr(connector, "file_low"):
        for item_id in scheduler.memory.pending_filings(connector.name):
            await file_pending(scheduler, connector, item_id)
    attempted = await process_pending(scheduler, connector)
    if hasattr(connector, "poll_batch"):
        items, commit = await connector.poll_batch()
    else:
        items, commit = await connector.poll(), (lambda: None)
    scheduler.memory.stage_items(connector.name, items, scheduler.now().timestamp())
    maybe = commit()
    if inspect.isawaitable(maybe):
        await maybe
    await process_pending(scheduler, connector, exclude=attempted)
    if hasattr(connector, "missing_in_inbox"):
        await drop_missing_inbox(scheduler, connector)


async def poll_once(scheduler: "Scheduler") -> None:
    """Poll all configured connectors concurrently."""
    results = await asyncio.gather(
        *(poll_connector(scheduler, connector) for connector in scheduler.connectors),
        return_exceptions=True,
    )
    for connector, result in zip(scheduler.connectors, results):
        if isinstance(result, BaseException):
            log.warning("Polling %s failed (%s)", connector.name, type(result).__name__)


def mark_connectors(scheduler: "Scheduler") -> dict[str, Connector]:
    """Return connectors that support marking items read."""
    return {
        connector.name: connector for connector in scheduler.connectors
        if hasattr(connector, "mark_seen_batch") or hasattr(connector, "mark_seen")
    }


async def mark_read(scheduler: "Scheduler", rows) -> None:
    """Mark email read once the owner has been shown it, so the mailbox stays readable.
    The code picks which messages; the model and email content never choose."""
    connectors = mark_connectors(scheduler)
    batches: dict[tuple[str, str, str], list[str]] = {}
    for row in rows:
        if row is None or row["filed"] or row["marked_read"]:
            continue
        if row["source"] not in connectors:
            continue
        batches.setdefault(_mark_batch_key(row["source"], row["item_id"]), []).append(row["item_id"])
    for (source, _, _), item_ids in batches.items():
        connector = connectors[source]
        if hasattr(connector, "mark_seen_batch"):
            try:
                succeeded = await connector.mark_seen_batch(item_ids)
            except Exception as exc:
                log.warning("Marking mail read failed (%s)", type(exc).__name__)
                continue
            for item_id in succeeded:
                scheduler.memory.note_marked_read(source, item_id)
            continue
        for item_id in item_ids:
            try:
                if await connector.mark_seen(item_id):
                    scheduler.memory.note_marked_read(source, item_id)
            except Exception as exc:
                log.warning("Marking mail read failed (%s)", type(exc).__name__)


def ensure_mark_worker(scheduler: "Scheduler") -> None:
    """Start the background mark-read worker task if it is not running."""
    if scheduler._mark_worker is None or scheduler._mark_worker.done():
        scheduler._mark_worker = asyncio.get_running_loop().create_task(mark_read_worker(scheduler))


def enqueue_mark_read(scheduler: "Scheduler", rows) -> None:
    """Queue shown mail rows to be marked read in the background."""
    connectors = mark_connectors(scheduler)
    enqueued = False
    for row in rows:
        if row["filed"] or row["marked_read"]:
            continue
        if row["source"] not in connectors:
            continue
        key = (row["source"], row["item_id"])
        if key in scheduler._mark_pending:
            continue
        scheduler._mark_pending.add(key)
        scheduler._mark_queue.put_nowait(key)
        enqueued = True
    if enqueued:
        ensure_mark_worker(scheduler)


async def mark_read_worker(scheduler: "Scheduler") -> None:
    """Drain queued mark-read requests in batches until stopped."""
    while True:
        first = await scheduler._mark_queue.get()
        if first is None:
            scheduler._mark_queue.task_done()
            return
        items = [first]
        stopping = False
        while True:
            try:
                nxt = scheduler._mark_queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if nxt is None:
                stopping = True
                scheduler._mark_queue.task_done()
                break
            items.append(nxt)
        try:
            rows = [scheduler.memory.triage_row(source, item_id) for source, item_id in items]
            await mark_read(scheduler, rows)
        except Exception as exc:
            log.warning("Marking mail read failed (%s)", type(exc).__name__)
        finally:
            for key in items:
                scheduler._mark_pending.discard(key)
                scheduler._mark_queue.task_done()
        if stopping:
            return


async def drain_mark_read(scheduler: "Scheduler") -> None:
    """Signal the mark-read worker to finish queued items and await its exit."""
    if scheduler._mark_worker is not None and not scheduler._mark_worker.done():
        scheduler._mark_queue.put_nowait(None)
        await scheduler._mark_worker
