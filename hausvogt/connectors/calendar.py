"""Proton Calendar connector: reads shared ICS feeds, adds events by emailing the owner an invite."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from threading import Lock
from uuid import uuid4
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx
import recurring_ical_events
from icalendar import Calendar, Event, vCalAddress
from recurring_ical_events.adapters.event import EventAdapter
from recurring_ical_events.selection.name import ComponentsWithName
from recurring_ical_events.series import Series

from .base import Connector, Item, Tool, load_fired_ids, save_fired_ids, tool_schema, write_private_atomic

log = logging.getLogger(__name__)


_UTC = timezone.utc
_CACHE_SECONDS = 600
_MAX_FEED_BYTES = 5_000_000
_MAX_RULE_WORK = 20_000
_MAX_FEED_WORK = 250_000
_MAX_FEED_OCCURRENCES = 10_000
_MAX_FEED_TEXT = 5_000_000
_MAX_RECURRENCE_DATES = 366
_PERIOD_COST = {'DAILY': 1, 'WEEKLY': 1, 'MONTHLY': 2, 'YEARLY': 12}
_BAD_EVENT = (AttributeError, IndexError, KeyError, OverflowError, TypeError, ValueError)
_ASSIGNMENT_UID_PREFIX = 'event-assignment-'


@dataclass
class _Feed:
    url: str = field(repr=False)
    path: Path
    calendar: Calendar | None = None
    refresh_after: float = float('-inf')
    stale: bool = False
    loaded: bool = False


@dataclass(frozen=True)
class _Event:
    uid: str
    title: str
    description: str
    location: str
    start: datetime
    end: datetime
    all_day: bool

    @property
    def id(self) -> str:
        return f'{self.uid}+{self.start.isoformat()}'

    def meta(self) -> dict[str, str | bool]:
        meta: dict[str, str | bool] = {
            'start': self.start.isoformat(), 'end': self.end.isoformat(), 'location': self.location,
        }
        if self.all_day:
            meta['all_day'] = True
        return meta


def _parse_calendar(content: bytes) -> Calendar:
    calendar = Calendar.from_ical(content)
    if not isinstance(calendar, Calendar):
        raise ValueError('Expected an ICS calendar')
    return calendar


class _ExpansionLimit(ValueError):
    pass


class _BudgetedInterval(int):
    def __new__(cls, interval: int, advance: Callable[[], None]):
        value = super().__new__(cls, interval)
        value.advance = advance
        return value

    def __radd__(self, period: int) -> int:
        self.advance()
        return period + int(self)

    def __mul__(self, multiplier: int) -> '_BudgetedInterval':
        return _BudgetedInterval(int(self) * multiplier, self.advance)


def _properties(event, name):
    value = event.get(name, [])
    return value if isinstance(value, list) else [value]


def _valid_event(event) -> bool:
    try:
        if not event['UID'] or isinstance(event['UID'], list):
            return False
        adapter = EventAdapter(event)
        if not isinstance(adapter.raw_start, date) or not isinstance(adapter.raw_end, date):
            return False
        if not isinstance(adapter.sequence, int):
            return False
        if 'RECURRENCE-ID' in event and not adapter.recurrence_ids:
            return False
        rules = _properties(event, 'RRULE')
        if len(rules) > 8:
            return False
        for rule in rules:
            if (str(rule['FREQ'][0]).upper() not in _PERIOD_COST
                    or len(rule['FREQ']) != 1
                    or any(int(i) <= 0 for i in rule.get('INTERVAL', (1,)))
                    or any(len(rule.get(key, ())) > 1 for key in ('BYHOUR', 'BYMINUTE', 'BYSECOND'))
                    or any(len(values) > _MAX_RECURRENCE_DATES for values in rule.values())):
                return False
        return sum(len(value.dts) for key in ('EXDATE', 'RDATE')
                   for value in _properties(event, key)) <= _MAX_RECURRENCE_DATES
    except _BAD_EVENT:
        return False


def _event_query(calendar: Calendar):
    remaining = _MAX_FEED_WORK

    def spend(cost):
        nonlocal remaining
        if remaining < cost:
            raise _ExpansionLimit
        remaining -= cost

    class BoundedSeries(Series):
        def get_component_for_recurrence_id(self, recurrence_id):
            if self.this_and_future:
                spend(len(self.this_and_future))
            return super().get_component_for_recurrence_id(recurrence_id)

        class RecurrenceRules(Series.RecurrenceRules):
            def create_rule_with_start(self, rule_string):
                rule = super().create_rule_with_start(rule_string)
                cost = _PERIOD_COST[rule_string.upper().split('FREQ=', 1)[1].split(';', 1)[0]]
                cost *= 1 + len(rule._bysetpos or ()) + rule_string.count(',') // 8
                rule_remaining = _MAX_RULE_WORK

                def advance():
                    nonlocal rule_remaining
                    if rule_remaining < cost:
                        raise _ExpansionLimit
                    spend(cost)
                    rule_remaining -= cost

                rule._interval = _BudgetedInterval(rule._interval, advance)
                return rule

    filtered = calendar.copy()
    filtered.subcomponents = [event for event in calendar.walk('VEVENT') if _valid_event(event)]
    return recurring_ical_events.of(
        filtered, components=(ComponentsWithName('VEVENT', series=BoundedSeries),),
        calendar_query=_CalendarQuery, skip_bad_series=True,
    )


class _CalendarQuery(recurring_ical_events.CalendarQuery):
    suppressed_errors = (*recurring_ical_events.CalendarQuery.suppressed_errors, *_BAD_EVENT)


class CalendarConnector(Connector):
    name = 'calendar'

    @classmethod
    def skip_reason(cls, settings) -> str | None:
        # Invite settings alone are enough: Hausvogt keeps its own events and mails invites without a feed.
        if settings.calendar_ics_urls or (
            settings.invite_smtp_user and settings.invite_smtp_password and settings.invite_to
        ):
            return None
        return 'skipped (CALENDAR_ICS_URLS and INVITE_SMTP_* unset)'

    @classmethod
    def from_settings(cls, settings) -> 'CalendarConnector':
        return cls(list(settings.calendar_ics_urls), settings.tz, settings=settings)

    def __init__(self, ics_urls: list[str], tz: str | tzinfo, state_dir=None, *, settings=None):
        if state_dir is None:
            if settings is None:
                raise TypeError('CalendarConnector requires a state directory or settings')
            state_dir = settings.data_dir
        self.tz = ZoneInfo(tz) if isinstance(tz, str) else tz
        directory = Path(state_dir)
        self._feeds = [
            _Feed(url, directory / f'calendar-{hashlib.sha256(url.encode()).hexdigest()}.ics')
            for url in dict.fromkeys(ics_urls)
        ]
        self._fired_path = directory / 'calendar-fired.json'
        # Installs from before the rename keep their events file under its old name.
        legacy = directory / 'sidekick-events.ics'
        self._own_path = legacy if legacy.exists() else directory / 'hausvogt-events.ics'
        self._own_lock = asyncio.Lock()
        self._mailer = None
        if settings is not None and settings.invite_smtp_user and settings.invite_smtp_password and settings.invite_to:
            from .invites import InviteMailer
            self._mailer = InviteMailer(settings.invite_smtp_user, settings.invite_smtp_password, settings.invite_to)
        self._refresh_lock = asyncio.Lock()
        self._poll_lock = asyncio.Lock()
        self._expansion_lock = Lock()

    def _load_cached(self, path: Path) -> tuple[Calendar | None, float]:
        try:
            with path.open('rb') as stream:
                content = stream.read(_MAX_FEED_BYTES + 1)
            if len(content) > _MAX_FEED_BYTES:
                return None, float('-inf')
            calendar = _parse_calendar(content)
            age = max(0, time.time() - path.stat().st_mtime)
        except (OSError, ValueError):
            return None, float('-inf')
        return calendar, time.monotonic() + max(0, _CACHE_SECONDS - age)

    async def _refresh(self, client: httpx.AsyncClient, feed: _Feed) -> None:
        try:
            body = bytearray()
            async with client.stream('GET', feed.url) as response:
                response.raise_for_status()
                async for chunk in response.aiter_bytes():
                    if len(body) + len(chunk) > _MAX_FEED_BYTES:
                        raise ValueError('Calendar feed exceeds 5 MB')
                    body.extend(chunk)
            content = bytes(body)
            calendar = await asyncio.to_thread(_parse_calendar, content)
        except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
            if not feed.stale:
                parts = urlsplit(feed.url)
                host = parts.hostname if parts.scheme == "https" and parts.hostname else (
                    "a URL that does not start with https://")
                log.warning("Calendar feed from %s failed (%s); is it in EGRESS_EXTRA_HOSTS?", host, type(exc).__name__)
            feed.stale = True
        else:
            feed.calendar = calendar
            feed.stale = False
            write_private_atomic(feed.path, content)
        finally:
            feed.refresh_after = time.monotonic() + _CACHE_SECONDS

    async def _calendars(self) -> list[Calendar]:
        async with self._refresh_lock:
            for feed in self._feeds:
                if not feed.loaded:
                    feed.calendar, feed.refresh_after = await asyncio.to_thread(self._load_cached, feed.path)
                    feed.loaded = True
            now = time.monotonic()
            due = [feed for feed in self._feeds if feed.refresh_after <= now]
            if due:
                async with httpx.AsyncClient(timeout=15, follow_redirects=False, trust_env=True) as client:
                    await asyncio.gather(*(self._refresh(client, feed) for feed in due))
            own = await asyncio.to_thread(self._own_calendar)
            return [feed.calendar for feed in self._feeds if feed.calendar is not None] + ([own] if own else [])

    def _own_calendar(self) -> Calendar | None:
        try:
            return _parse_calendar(self._own_path.read_bytes())
        except FileNotFoundError:
            return None

    def _parse_time(self, value: str) -> datetime:
        parsed = datetime.fromisoformat(value)
        return parsed.replace(tzinfo=self.tz) if parsed.tzinfo is None else parsed

    async def add_event(self, title: str, start: str, end: str = '', location: str = '', description: str = '') -> str:
        title = ' '.join(title.split())[:200]
        if not title:
            raise ValueError('title is required')
        if len(start) == 10:
            first = date.fromisoformat(start)
            last = date.fromisoformat(end[:10]) if end else first
            if last < first:
                raise ValueError('end must be on or after start')
            dtstart, dtend = first, last + timedelta(days=1)
            when = first.isoformat() if last == first else f'{first.isoformat()} to {last.isoformat()}'
        else:
            first = self._parse_time(start)
            dtstart = first.astimezone(_UTC)
            dtend = self._parse_time(end).astimezone(_UTC) if end else dtstart + timedelta(hours=1)
            if dtend <= dtstart:
                raise ValueError('end must be after start')
            when = f'{self._local(dtstart):%a %Y-%m-%d %H:%M}-{self._local(dtend):%H:%M}'
        event = Event()
        event.add('uid', f'{uuid4()}@hausvogt')
        event.add('dtstamp', datetime.now(_UTC))
        event.add('dtstart', dtstart)
        event.add('dtend', dtend)
        event.add('summary', title)
        event.add('sequence', 0)
        if location.strip():
            event.add('location', location.strip()[:300])
        if description.strip():
            event.add('description', description.strip()[:2000])
        async with self._own_lock:
            own = await asyncio.to_thread(self._own_calendar)
            if own is None:
                own = Calendar()
                own.add('prodid', '-//Hausvogt//EN')
                own.add('version', '2.0')
            own.add_component(event)
            write_private_atomic(self._own_path, own.to_ical())
        added = f'Added "{title}" ({when}) to Hausvogt\'s calendar.'
        if self._mailer is None:
            return added + ' Invites are not configured, so it is not in Proton Calendar.'
        invite = Calendar()
        invite.add('prodid', '-//Hausvogt//EN')
        invite.add('version', '2.0')
        invite.add('method', 'REQUEST')
        sent = Event.from_ical(event.to_ical())
        sent.add('organizer', vCalAddress(f'mailto:{self._mailer.user}'), parameters={'cn': 'Hausvogt'})
        sent.add('attendee', vCalAddress(f'mailto:{self._mailer.owner}'),
                 parameters={'role': 'REQ-PARTICIPANT', 'partstat': 'NEEDS-ACTION', 'rsvp': 'TRUE'})
        invite.add_component(sent)
        try:
            await self._mailer.send(f'Invitation: {title} ({when})', f'{title}\n{when}\n{location}'.strip(),
                                    invite.to_ical())
        except Exception as exc:
            log.warning('Calendar invite failed (%s)', type(exc).__name__)
            return added + ' Emailing the invite failed, so it is not in Proton Calendar yet.'
        return added + ' An invite was emailed to the owner; accepting it adds the event to Proton Calendar.'

    def _local(self, value: date | datetime) -> datetime:
        if not isinstance(value, datetime):
            return datetime.combine(value, datetime.min.time(), self.tz)
        if value.tzinfo is None:
            return value.replace(tzinfo=self.tz)
        return value.astimezone(self.tz)

    async def _expand(self, calendars: list[Calendar], start: datetime, end: datetime, *, starts_only=False) -> list[_Event]:
        return await asyncio.to_thread(self._expand_in_worker, calendars, start, end, starts_only=starts_only)

    def _expand_in_worker(self, calendars, start, end, *, starts_only):
        with self._expansion_lock:
            return self._expand_events(calendars, start, end, starts_only=starts_only)

    def _expand_events(self, calendars, start, end, *, starts_only):
        low, high = start.astimezone(_UTC), end.astimezone(_UTC)
        if high <= low:
            return []
        # Query in the owner's timezone for date-only and floating events. Pad
        # the range across DST folds, then compare absolute instants below.
        query_start = self._local(low) - timedelta(days=1)
        query_end = self._local(high) + timedelta(days=1)
        events = {}
        for calendar in calendars:
            remaining = _MAX_FEED_OCCURRENCES
            text_remaining = _MAX_FEED_TEXT
            try:
                query = _event_query(calendar)
            except _CalendarQuery.suppressed_errors:
                continue
            for series in query.series:
                if not remaining:
                    break
                found = []
                try:
                    for occurrence in series.between(query_start, query_end):
                        remaining -= 1
                        event = self._event_in_range(occurrence, low, high, starts_only)
                        if event is not None:
                            size = len(event.uid) + len(event.title) + len(event.description) + len(event.location)
                            if size <= text_remaining:
                                text_remaining -= size
                                found.append(event)
                        if not remaining:
                            break
                except _CalendarQuery.suppressed_errors:
                    continue
                for event in found:
                    events.setdefault(event.id, event)
        return sorted(events.values(), key=lambda event: event.start.astimezone(_UTC))

    def _event_in_range(self, occurrence, low, high, starts_only):
        raw_start, raw_end = occurrence.start, occurrence.end
        local_start, local_end = self._local(raw_start), self._local(raw_end)
        actual_start, actual_end = local_start.astimezone(_UTC), local_end.astimezone(_UTC)
        if actual_start >= high or (actual_start < low and (starts_only or actual_end <= low)):
            return None
        component = occurrence.as_component(False)
        if str(component.get('STATUS', '')).upper() == 'CANCELLED':
            return None
        return _Event(
            str(occurrence.uid), str(component.get('SUMMARY', '(untitled event)')),
            str(component.get('DESCRIPTION', '')), str(component.get('LOCATION', '')),
            local_start, local_end, not isinstance(raw_start, datetime),
        )

    @staticmethod
    def _format(events: list[_Event]) -> str:
        return json.dumps([
            {'id': event.id, 'title': event.title, 'description': event.description,
             **event.meta(), 'all_day': event.all_day}
            for event in events
        ], ensure_ascii=False)

    def _now(self) -> datetime:
        return datetime.now(_UTC)

    async def _require_calendars(self) -> list[Calendar]:
        calendars = await self._calendars()
        if self._feeds and all(feed.calendar is None for feed in self._feeds):
            raise RuntimeError('Calendar feed unavailable')
        return calendars

    async def events_between(self, start_date: str, end_date: str) -> str:
        # Models often pass full datetimes; the date part is what matters.
        start, end = date.fromisoformat(start_date.strip()[:10]), date.fromisoformat(end_date.strip()[:10])
        if end < start:
            raise ValueError('end_date must be on or after start_date')
        calendars = await self._require_calendars()
        return self._format(await self._expand(calendars, self._local(start), self._local(end + timedelta(days=1))))

    def all_feeds_read(self) -> bool:
        """Whether every configured feed has data (fresh or cached) since the last refresh."""
        return all(feed.calendar is not None for feed in self._feeds)

    async def events_on(self, day: date) -> list[dict[str, Any]]:
        """All events overlapping a local day."""
        calendars = await self._require_calendars()
        start = self._local(day)
        events = await self._expand(calendars, start, self._local(day + timedelta(days=1)))
        return [
            {
                'id': event.id,
                'start': event.start,
                'end': event.end,
                'all_day': event.all_day,
                'title': event.title,
                'location': event.location,
            }
            for event in events
        ]

    async def assignments_between(self, start: datetime, end: datetime) -> list[dict[str, Any]]:
        """Canvas assignments (UID prefix 'event-assignment-') due in [start, end)."""
        calendars = await self._require_calendars()
        local_start, local_end = self._local(start), self._local(end)
        events = await self._expand(calendars, self._local(local_start.date()), local_end)
        low, high = local_start.astimezone(_UTC), local_end.astimezone(_UTC)
        assignments = []
        for event in events:
            if not event.uid.startswith(_ASSIGNMENT_UID_PREFIX):
                continue
            event_utc = event.start.astimezone(_UTC)
            if event.all_day:
                if not (local_start.date() <= event.start.date() and event_utc < high):
                    continue
            elif not (low <= event_utc < high):
                continue
            assignments.append({
                'id': event.id,
                'due': event.start,
                'all_day': event.all_day,
                'title': event.title,
                'location': event.location,
            })
        return assignments

    async def today(self) -> str:
        day = self._local(self._now()).date().isoformat()
        return await self.events_between(day, day)

    async def upcoming(self, hours: int = 24) -> str:
        calendars = await self._require_calendars()
        now = self._now()
        return self._format(await self._expand(calendars, now, now + timedelta(hours=hours), starts_only=True))

    async def find_event(self, query: str, days: int = 30) -> str:
        calendars = await self._require_calendars()
        now = self._now()
        occurrences = await self._expand(calendars, now, now + timedelta(days=days))
        term = query.casefold()
        return self._format([
            event for event in occurrences
            if any(term in text.casefold() for text in (event.title, event.description, event.location))
        ])

    async def poll_batch(self) -> tuple[list[Item], Callable[[], None]]:
        async with self._poll_lock:
            calendars = await self._calendars()
            now = self._now()
            end = now + timedelta(minutes=30, microseconds=1)
            events = await self._expand(calendars, now, end, starts_only=True)
            if not events:
                return [], lambda: None
            fired = load_fired_ids(self._fired_path)
            items = [
                Item(self.name, event.id, event.title, event.description[:4000], event.meta())
                for event in events if event.id not in fired
            ]

            def commit() -> None:
                if items:
                    fired.update(item.id for item in items)
                    save_fired_ids(self._fired_path, fired)

            return items, commit

    async def health(self) -> str:
        calendars = await self._calendars()
        count = await asyncio.to_thread(self._count_events, calendars)
        status = f'fetched {count} events from {len(calendars)} calendars'
        missing = sum(feed.calendar is None for feed in self._feeds)  # Hausvogt's own events file isn't a feed.
        stale = sum(feed.stale and feed.calendar is not None for feed in self._feeds)
        if missing:
            status += f' ({missing} unavailable)'
        if stale:
            status += f' ({stale} using cached data)'
        return f'calendar {status}' if missing else f'ok {status}'

    def _count_events(self, calendars):
        with self._expansion_lock:
            return sum(len(calendar.walk('VEVENT')) for calendar in calendars)

    def tools(self) -> list[Tool]:
        day = {'type': 'string', 'format': 'date'}
        return [
            Tool('events_between', 'List events on the given local dates, inclusive.',
                 tool_schema({'start_date': day, 'end_date': day}, 'start_date', 'end_date'), self.events_between),
            Tool('today', 'List events on the current local date.',
                 tool_schema({}), self.today),
            Tool('upcoming', 'List events starting within the next specified hours.',
                 tool_schema({'hours': {'type': 'integer', 'minimum': 1, 'default': 24}}),
                 self.upcoming),
            Tool('find_event', 'Search upcoming event titles, descriptions, and locations.',
                 tool_schema({'query': {'type': 'string'},
                              'days': {'type': 'integer', 'minimum': 1, 'default': 30}}, 'query'), self.find_event),
            Tool('add_event', "Add an event to the owner's calendar and email the owner an invite to accept. "
                 'start and end are ISO 8601 local datetimes, or YYYY-MM-DD dates for all-day events. '
                 'Always pass end when the owner gives an end time or a duration (5:00 to 5:30 PM means end '
                 '17:30); only without one does end default to one hour after start.',
                 tool_schema({'title': {'type': 'string'}, 'start': {'type': 'string'},
                              'end': {'type': 'string'}, 'location': {'type': 'string'}, 'description': {'type': 'string'}},
                             'title', 'start'), self.add_event, owner_write=True),
        ]
