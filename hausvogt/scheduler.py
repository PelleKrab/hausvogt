"""Thin timing, quiet-hours, and loop coordinator delegating to feature modules."""

import asyncio
import logging
from datetime import date, datetime, time
from functools import partial

from .agent import Agent
from .config import Settings
from .connectors.base import Connector
from .features import briefs, delivered, inbox, todos, triage, unsubscribe
from .features.inbox import MAIL_HINT
from .features.todos import checkin_bare, checkin_pairs, looks_like_request
from .features.triage import MAX_FILING_ATTEMPTS, rule_category
from .features.unsubscribe import unsubscribe_link
from .transport import Send, Transport

log = logging.getLogger(__name__)

__all__ = [
    "MAIL_HINT",
    "MAX_FILING_ATTEMPTS",
    "Scheduler",
    "checkin_bare",
    "checkin_pairs",
    "is_quiet",
    "looks_like_request",
    "rule_category",
    "unsubscribe_link",
]


def is_quiet(now: time, hours: tuple[time, time]) -> bool:
    """Return whether a local time falls inside the configured quiet-hours window."""
    start, end = hours
    if start <= end:
        return start <= now < end
    return now >= start or now < end


class Scheduler:
    """Coordinates connector polling, notifications, briefs, and feature state."""

    def __init__(self, settings: Settings, agent: Agent, connectors: list[Connector], send: Send | None = None):
        self.settings = settings
        self.agent = agent
        self.memory = agent.memory
        self.connectors = connectors
        if hasattr(self.memory, "register_mail_sources"):
            self.memory.register_mail_sources(c.name for c in connectors if getattr(c, "is_mail", False))
        self.send = send
        self.wake_notifications = asyncio.Event()
        self.inbox_lock = asyncio.Lock()
        self._no_unsubscribe: dict[str, float] = {}
        self._background: set[asyncio.Task] = set()
        self.brief_lock = asyncio.Lock()
        self.notification_lock = asyncio.Lock()
        self.filing_lock = asyncio.Lock()
        if settings.invite_smtp_user:
            # Hausvogt's own invites triaged before the rule existed stop showing up too.
            self.memory.bury_sender(settings.invite_smtp_user)
        self._mark_queue: asyncio.Queue[tuple[str, str] | None] = asyncio.Queue()
        self._mark_pending: set[tuple[str, str]] = set()
        self._mark_worker: asyncio.Task | None = None

    def _connector(self, source: str) -> Connector | None:
        return next((connector for connector in self.connectors if connector.name == source), None)

    def now(self) -> datetime:
        """Return the current local time in the configured timezone."""
        return datetime.now(self.settings.tz)

    def is_quiet(self, current: time | None = None) -> bool:
        """Return whether the given (or current) local time is within quiet hours."""
        return is_quiet(current or self.now().time(), self.settings.quiet_hours)

    # -- Triage, polling, filing, and mark-read --

    async def _poll_connector(self, connector: Connector):
        await triage.poll_connector(self, connector)

    async def poll_once(self):
        await triage.poll_once(self)

    async def _mark_read(self, rows):
        await triage.mark_read(self, rows)

    async def drain_mark_read(self):
        await triage.drain_mark_read(self)

    # -- Inbox, urgent pushes, and ignore/low-priority actions --

    def can_act_on_mail(self, source: str) -> bool:
        return inbox.can_act_on_mail(self, source)

    def _inbox_line(self, row) -> str:
        return inbox.inbox_line(self, row)

    def inbox_text(self, now: datetime | None = None, listed: list | None = None,
                   eligible: list | None = None) -> str:
        return inbox.inbox_text(self, now, listed, eligible)

    async def send_inbox(self, send: Send, channel: str = ""):
        await inbox.send_inbox(self, send, channel)

    def remember_push(self, text: str, source: str, item_id: str):
        inbox.remember_push(self, text, source, item_id)

    def mail_target(self, quoted: str, number: int | None, channel: str = "",
                    *, transport: Transport | None = None) -> tuple[str, str] | str:
        return inbox.mail_target(self, quoted, number, channel, transport=transport)

    def ignore_numbers(self, numbers: list[int] | None, channel: str = "", *, action: str = "ignore") -> str:
        return inbox.ignore_numbers(self, numbers, channel, action=action)

    async def low_numbers(self, numbers: list[int] | None, channel: str = "") -> str:
        return await inbox.low_numbers(self, numbers, channel)

    # -- Unsubscribe weekly list --

    def missing_unsubscribe(self, now: datetime | None = None) -> list[str]:
        return unsubscribe.missing_unsubscribe(self, now)

    async def fill_unsubscribe_links(self, now: datetime | None = None):
        await unsubscribe.fill_unsubscribe_links(self, now)

    def unsubscribe_text(self, now: datetime | None = None) -> tuple[str, list | None]:
        return unsubscribe.unsubscribe_text(self, now)

    # -- Briefs, calendar agenda, and event/reminder/urgent notifications --

    async def _day_events(self, day: date, after: float | None = None) -> list[str]:
        return await briefs.day_events(self, day, after)

    async def today_text(self, now: datetime | None = None) -> str:
        return await briefs.today_text(self, now)

    async def brief(self, kind: str, now: datetime | None = None) -> str:
        return await briefs.build_brief(self, kind, now or self.now(), self.memory.deferred_urgent())

    async def send_brief(self, kind: str, send: Send, now: datetime | None = None) -> bool:
        return await briefs.send_brief(self, kind, send, now)

    async def notify_once(self, now: datetime | None = None):
        if self.send is None:
            return
        async with self.notification_lock:
            await briefs.notify(self, self.send, now)

    # -- Todos, top-3, and check-ins --

    async def send_top3_question(self, send: Send, now: datetime | None = None) -> bool:
        return await todos.send_top3_question(self, send, now)

    async def send_top3(self, text: str, send: Send, now: datetime | None = None, replace: bool = False):
        await todos.send_top3(self, text, send, now, replace)

    def is_top3_answer(self, quoted: str | int, now: datetime | None = None,
                       *, inline: bool = False, transport: Transport | None = None) -> bool:
        return todos.is_top3_answer(self, quoted, now, inline=inline, transport=transport)

    async def send_checkin(self, send: Send, now: datetime | None = None) -> bool:
        return await todos.send_checkin(self, send, now)

    def resolve_bare_checkin(self, outcome: str, now: datetime | None = None, *, quoted: str = "",
                             explicit: bool = False, transport: Transport | None = None) -> str | None:
        return todos.resolve_bare_checkin(self, outcome, now, quoted=quoted, explicit=explicit, transport=transport)

    def resolve_checkin(self, pairs: list[tuple[str, int]], now: datetime | None = None,
                        *, quoted: str = "", transport: Transport | None = None) -> str:
        return todos.resolve_checkin(self, pairs, now, quoted=quoted, transport=transport)

    # -- Timing and main loop --

    async def scheduled_brief_once(self, now: datetime | None = None):
        if self.send is None:
            return
        now = now or self.now()
        if now.time() >= self.settings.evening_wrap:
            kind = "evening"
        elif now.time() >= self.settings.morning_brief:
            kind = "morning"
        else:
            return
        notice = f"{kind}:{now.date()}"
        if not self.memory.noticed(notice):
            if await self.send_brief(kind, self.send, now):
                self.memory.mark_notice(notice)
        if kind == "morning" and not self.memory.noticed(f"top3-asked:{now.date()}"):
            if await self.send_top3_question(self.send, now):
                self.memory.mark_notice(f"top3-asked:{now.date()}")
        if kind == "evening" and not self.memory.noticed(f"checkin:{now.date()}"):
            if not self.memory.focus(now.date().isoformat()) or await self.send_checkin(self.send, now):
                self.memory.mark_notice(f"checkin:{now.date()}")
        weekly = f"unsubscribe:{now.date()}"
        if kind == "evening" and now.weekday() == 6 and not self.memory.noticed(weekly):
            await self.fill_unsubscribe_links(now)
            text, keyboard = self.unsubscribe_text(now)
            if delivered(await self.send(text, keyboard=keyboard)):
                self.memory.mark_notice(weekly)

    async def _loop(self, name: str, action, interval: float, wake: asyncio.Event | None = None):
        backoff = 1
        while True:
            try:
                if wake is not None:
                    wake.clear()
                await action()
            except Exception as exc:
                log.warning("%s failed (%s); retrying in %ss", name, type(exc).__name__, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60)
                continue
            backoff = 1
            if wake is None:
                await asyncio.sleep(interval)
            else:
                try:
                    await asyncio.wait_for(wake.wait(), interval)
                except TimeoutError:
                    pass

    async def run(self):
        try:
            async with asyncio.TaskGroup() as tasks:
                for connector in self.connectors:
                    tasks.create_task(self._loop(f"{connector.name} poll", partial(self._poll_connector, connector),
                                                 self.settings.poll_minutes * 60))
                if self.send is not None:
                    tasks.create_task(self._loop("Notifications", self.notify_once, 15, self.wake_notifications))
                    tasks.create_task(self._loop("Scheduled brief", self.scheduled_brief_once, 30))
                if not self.connectors and self.send is None:
                    await asyncio.Event().wait()
        finally:
            await self.drain_mark_read()
