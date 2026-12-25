import asyncio
import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from hausvogt.agent import Triage
from hausvogt.config import Settings
from hausvogt.connectors.calendar import CalendarConnector
from hausvogt.memory import Memory
from hausvogt.scheduler import Scheduler


@pytest.fixture
def feed(tmp_path, monkeypatch):
    raw = (Path(__file__).parent / 'fixtures' / 'proton_calendar.ics').read_bytes()
    calls = []
    responses = {'/calendar.ics': (200, raw)}

    def handler(request):
        calls.append(request.url.path)
        status, content = responses[request.url.path]
        return httpx.Response(status, content=content)

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, 'AsyncClient',
                        lambda **kwargs: client(transport=httpx.MockTransport(handler), **kwargs))

    def connector(paths=('/calendar.ics',)):
        urls = [f'https://calendar.example.net{path}' for path in paths]
        return CalendarConnector(urls, 'America/Los_Angeles', tmp_path)

    return connector, calls, responses


def test_calendar_feed_does_not_follow_redirects(tmp_path, monkeypatch):
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if request.url.path == '/moved.ics':
            return httpx.Response(404)
        return httpx.Response(302, headers={'Location': '/moved.ics'})

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, 'AsyncClient',
                        lambda **kwargs: client(transport=httpx.MockTransport(handler), **kwargs))
    calendar = CalendarConnector(['https://calendar.example.net/calendar.ics'], 'UTC', tmp_path)
    with pytest.raises(RuntimeError, match='Calendar feed unavailable'):
        asyncio.run(calendar.events_between('2026-03-08', '2026-04-05'))
    assert calls == ['/calendar.ics']


def test_recurrence_exdate_override_and_local_times(feed):
    connector, calls, _ = feed
    calendar = connector()
    events = json.loads(asyncio.run(calendar.events_between('2026-03-08', '2026-04-05')))
    assert [(event['title'], event['start'], event['end']) for event in events] == [
        ('All-day event', '2026-03-08T00:00:00-08:00', '2026-03-09T00:00:00-07:00'),
        ('Weekly planning', '2026-03-15T01:00:00-07:00', '2026-03-15T02:00:00-07:00'),
        ('UTC event', '2026-03-15T09:15:00-07:00', '2026-03-15T10:00:00-07:00'),
        ('Paris event', '2026-03-15T10:00:00-07:00', '2026-03-15T10:30:00-07:00'),
        ('Weekly planning (moved)', '2026-03-30T02:00:00-07:00', '2026-03-30T03:30:00-07:00'),
        ('Weekly planning', '2026-04-05T00:00:00-07:00', '2026-04-05T01:00:00-07:00'),
    ]
    assert [event['all_day'] for event in events] == [True, False, False, False, False, False]
    assert asyncio.run(calendar.events_between('2026-03-22', '2026-03-22')) == '[]'
    assert asyncio.run(calendar.events_between('2026-03-29', '2026-03-29')) == '[]'
    # Models often pass datetimes; the date part selects the days.
    assert asyncio.run(calendar.events_between('2026-03-08T12:00:00', '2026-04-05T23:59:59')) == json.dumps(events)
    assert calls == ['/calendar.ics']


def test_poll_once_per_occurrence_including_restart(feed, monkeypatch):
    connector, calls, _ = feed
    calendar = connector()
    now = datetime.fromisoformat('2026-03-15T07:30:00+00:00')
    monkeypatch.setattr(CalendarConnector, '_now', lambda self: now)
    [first] = asyncio.run(calendar.poll())
    assert first.id == 'weekly@example.net+2026-03-15T01:00:00-07:00'
    assert first.meta == {'start': '2026-03-15T01:00:00-07:00', 'end': '2026-03-15T02:00:00-07:00',
                          'location': 'Conference room'}
    assert asyncio.run(calendar.poll()) == []
    assert asyncio.run(connector().poll()) == []
    now = datetime.fromisoformat('2026-03-30T08:35:00+00:00')
    [moved] = asyncio.run(calendar.poll())
    assert moved.id == 'weekly@example.net+2026-03-30T02:00:00-07:00'
    assert calls == ['/calendar.ics']


def test_midnight_reminder_only_pushes_the_timed_event(feed, tmp_path, monkeypatch):
    connector, _, responses = feed
    responses['/calendar.ics'] = 200, (
        b'BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Test//EN\r\n'
        b'BEGIN:VEVENT\r\nUID:all-day@test\r\nDTSTART;VALUE=DATE:20260308\r\n'
        b'SUMMARY:All-day event\r\nEND:VEVENT\r\n'
        b'BEGIN:VEVENT\r\nUID:midnight@test\r\nDTSTART;TZID=America/Los_Angeles:20260308T000000\r\n'
        b'SUMMARY:Midnight event\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n'
    )
    calendar = connector()
    memory = Memory(tmp_path / 'db', calendar.tz)
    agent = SimpleNamespace(memory=memory, triage=AsyncMock(return_value=Triage('fyi', '', '')))
    push = AsyncMock(return_value=True)
    scheduler = Scheduler(Settings(tz=calendar.tz), agent, [calendar], push)
    poll_time = datetime(2026, 3, 7, 23, 35, tzinfo=calendar.tz)
    monkeypatch.setattr(calendar, '_now', lambda: poll_time)
    monkeypatch.setattr(scheduler, 'now', lambda: poll_time)

    async def run():
        await scheduler.poll_once()
        await scheduler.notify_once(poll_time + timedelta(minutes=10))

    try:
        asyncio.run(run())
        rows = memory.events(poll_time.timestamp(), (poll_time + timedelta(minutes=30)).timestamp())
        assert {row['title']: row['all_day'] for row in rows} == {'All-day event': 1, 'Midnight event': 0}
        push.assert_awaited_once_with('Upcoming calendar event\n00:00  Midnight event')
    finally:
        memory.close()


@pytest.mark.parametrize(('change', 'should_push'), [
    ('cancelled', False),
    ('excluded', False),
    ('moved', False),
    ('unchanged', True),
    ('unavailable', True),
    ('other feed up', True),
])
def test_reminder_rechecks_polled_occurrence(feed, tmp_path, monkeypatch, change, should_push):
    connector, calls, responses = feed
    path = '/calendar.ics'
    event = (
        b'BEGIN:VEVENT\r\nUID:meeting@test\r\nDTSTART:20260315T170000Z\r\n'
        b'DTEND:20260315T173000Z\r\nSUMMARY:Team meeting\r\nEND:VEVENT\r\n'
    )
    original = b'BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Test//EN\r\n' + event + b'END:VCALENDAR\r\n'
    responses[path] = 200, original
    calendar = connector()
    memory = Memory(tmp_path / 'db', calendar.tz)
    agent = SimpleNamespace(memory=memory, triage=AsyncMock(return_value=Triage('fyi', '', '')))
    push = AsyncMock(return_value=True)
    scheduler = Scheduler(Settings(tz=calendar.tz), agent, [calendar], push)
    poll_time = datetime(2026, 3, 15, 9, 30, tzinfo=calendar.tz)
    start = poll_time + timedelta(minutes=30)
    monkeypatch.setattr(calendar, '_now', lambda: poll_time)
    monkeypatch.setattr(scheduler, 'now', lambda: poll_time)

    async def run():
        await scheduler.poll_once()
        [row] = memory.events(poll_time.timestamp(), start.timestamp() + 1)
        assert row['event_start'] == start.timestamp()
        if change == 'cancelled':
            responses[path] = 200, original.replace(b'END:VEVENT', b'STATUS:CANCELLED\r\nEND:VEVENT')
        elif change == 'excluded':
            responses[path] = 200, original.replace(
                b'END:VEVENT', b'RRULE:FREQ=WEEKLY\r\nEXDATE:20260315T170000Z\r\nEND:VEVENT',
            )
        elif change == 'moved':
            responses[path] = 200, original.replace(b'T170000Z', b'T180000Z').replace(b'T173000Z', b'T183000Z')
        elif change == 'unavailable':
            responses[path] = 503, b'Outage'
            # A restart without its feed cache must still honor the SQLite reminder.
            [cached] = tmp_path.glob('calendar-*.ics')
            cached.unlink()
            scheduler.connectors = [connector()]
        elif change == 'other feed up':
            # The event's feed is down with no cache while another feed answers: not a cancellation.
            responses[path] = 503, b'Outage'
            responses['/up.ics'] = 200, b'BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Test//EN\r\nEND:VCALENDAR\r\n'
            [cached] = tmp_path.glob('calendar-*.ics')
            cached.unlink()
            scheduler.connectors = [connector((path, '/up.ics'))]
        calendar._feeds[0].refresh_after = float('-inf')

        await scheduler.notify_once(start - timedelta(minutes=15))
        assert calls.count(path) == 2
        assert memory.noticed(json.dumps(['event', row['source'], row['item_id'], row['event_start']]))
        await scheduler.notify_once(start - timedelta(minutes=14))

    try:
        asyncio.run(run())
        if should_push:
            push.assert_awaited_once_with('Upcoming calendar event\n10:00  Team meeting')
        else:
            push.assert_not_awaited()
    finally:
        memory.close()


def test_tools_across_dst_fold(feed, monkeypatch):
    connector, _, _ = feed
    calendar = connector()
    now = datetime.fromisoformat('2026-11-01T08:50:00+00:00')
    monkeypatch.setattr(CalendarConnector, '_now', lambda self: now)
    [event] = json.loads(asyncio.run(calendar.upcoming(hours=1)))
    assert event['start'] == '2026-11-01T01:10:00-08:00'
    assert json.loads(asyncio.run(calendar.today())) == [event]
    assert json.loads(asyncio.run(calendar.find_event('ROLL BACK'))) == [event]
    [item] = asyncio.run(calendar.poll())
    assert item.id == event['id']
    assert all(not tool.side_effect for tool in calendar.tools())


@pytest.mark.parametrize(('status', 'content'), [(503, b'Outage'), (200, b'invalid ICS')])
def test_uses_last_good_disk_cache_after_refresh_failure(feed, tmp_path, status, content):
    connector, calls, responses = feed
    assert asyncio.run(connector().health()) == 'ok fetched 6 events from 1 calendars'
    [cached] = tmp_path.glob('calendar-*.ics')
    old = time.time() - 601
    os.utime(cached, (old, old))
    responses['/calendar.ics'] = status, content
    responses['/other.ics'] = 503, b'Outage'
    restarted = connector(('/calendar.ics', '/other.ics'))
    assert asyncio.run(restarted.health()) == 'calendar fetched 6 events from 1 calendars (1 unavailable) (1 using cached data)'
    assert len(json.loads(asyncio.run(restarted.events_between('2026-03-15', '2026-03-15')))) == 3
    assert calls.count('/calendar.ics') == 2
    assert calls.count('/other.ics') == 1
    assert b'BEGIN:VCALENDAR' in cached.read_bytes()


def test_oversized_feed_keeps_last_good_calendar(feed, tmp_path, caplog):
    connector, calls, responses = feed
    path = '/calendar.ics'
    _, original = responses[path]
    calendar = connector((f'{path}?token=private-feed-token',))
    start, end = '2026-03-15', '2026-03-16'
    previous = asyncio.run(calendar.events_between(start, end))
    assert json.loads(previous)

    responses[path] = 200, (
        b'BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Test//EN\r\n'
        b'X-PADDING:' + b'x' * 5_000_000 + b'\r\nEND:VCALENDAR\r\n'
    )
    calendar._feeds[0].refresh_after = float('-inf')

    assert asyncio.run(calendar.events_between(start, end)) == previous
    assert calls == [path, path]
    [cached] = tmp_path.glob('calendar-*.ics')
    assert cached.read_bytes() == original
    assert 'Calendar feed from calendar.example.net failed' in caplog.text
    assert 'private-feed-token' not in caplog.text


def test_ics_urls_accept_webcal_and_quotes(tmp_path, monkeypatch):
    from hausvogt.config import Settings
    monkeypatch.delenv('CALENDAR_ICS_URLS', raising=False)
    env = tmp_path / '.env'
    env.write_text("CALENDAR_ICS_URLS=webcal://a.example/x.ics, 'https://b.example/y.ics',WEBCALS://c.example/z\n")
    assert Settings.load(env).calendar_ics_urls == (
        'https://a.example/x.ics', 'https://b.example/y.ics', 'https://c.example/z')


def test_add_event_invites_only_the_owner_and_shows_in_today(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from icalendar import Calendar

    from hausvogt.connectors import invites

    sent = []
    monkeypatch.setattr(invites.InviteMailer, '_send', lambda self, message: sent.append(message))
    monkeypatch.setattr(CalendarConnector, '_now', lambda self: datetime.fromisoformat('2026-12-10T12:00:00+00:00'))
    settings = SimpleNamespace(invite_smtp_user='bot@gmail.com', invite_smtp_password='x', invite_to='me@proton.me')
    calendar = CalendarConnector([], 'America/Denver', tmp_path, settings=settings)
    tool = next(tool for tool in calendar.tools() if tool.name == 'add_event')
    assert tool.owner_write and not tool.side_effect and 'to' not in tool.parameters['properties']
    result = asyncio.run(calendar.add_event('Dentist', '2026-12-10T15:00', location='Main St'))
    assert 'invite was emailed' in result
    [message] = sent
    assert (message['To'], message['From']) == ('me@proton.me', 'Hausvogt <bot@gmail.com>')
    from email.utils import parsedate_to_datetime
    assert parsedate_to_datetime(message['Date']).tzinfo is not None
    [invite] = [part for part in message.walk() if part.get_content_type() == 'text/calendar']
    event = Calendar.from_ical(invite.get_content()).walk('VEVENT')[0]
    assert str(event['ATTENDEE']) == 'mailto:me@proton.me'
    assert event.decoded('DTSTART') == datetime.fromisoformat('2026-12-10T22:00:00+00:00')
    [listed] = json.loads(asyncio.run(calendar.today()))
    assert (listed['title'], listed['start'], listed['location']) == ('Dentist', '2026-12-10T15:00:00-07:00', 'Main St')



def test_today_lists_whole_day_from_feed_before_any_poll(feed, tmp_path):
    from types import SimpleNamespace
    from zoneinfo import ZoneInfo

    from hausvogt.config import Settings
    from hausvogt.memory import Memory
    from hausvogt.scheduler import Scheduler

    connector, _, _ = feed
    tz = ZoneInfo('America/Los_Angeles')
    memory = Memory(tmp_path / 'db', tz)
    scheduler = Scheduler(Settings(tz=tz), SimpleNamespace(memory=memory), [connector()])
    morning = datetime(2026, 3, 15, 0, 30, tzinfo=tz)
    assert asyncio.run(scheduler.today_text(morning)) == (
        '01:00  Weekly planning\n09:15  UTC event\n10:00  Paris event')
    assert asyncio.run(scheduler.today_text(datetime(2026, 3, 8, 12, tzinfo=tz))) == 'All day  All-day event'


@pytest.mark.parametrize(('status', 'content', 'expected'), [
    (503, b'Outage', "Couldn't refresh calendar calendar"),
    (200, b'BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Test//EN\r\nEND:VCALENDAR\r\n', 'No events today.'),
])
def test_today_distinguishes_an_unavailable_feed_from_an_empty_calendar(feed, tmp_path, status, content, expected):
    connector, calls, responses = feed
    responses['/calendar.ics'] = status, content
    calendar = connector()
    memory = Memory(tmp_path / 'db', calendar.tz)
    scheduler = Scheduler(Settings(tz=calendar.tz), SimpleNamespace(memory=memory), [calendar])
    try:
        now = datetime(2026, 3, 15, 12, tzinfo=calendar.tz)
        assert asyncio.run(scheduler.today_text(now)) == expected
        assert calls == ['/calendar.ics']
    finally:
        memory.close()


def test_one_unavailable_feed_keeps_the_other_feeds_events(feed, tmp_path):
    connector, _, responses = feed
    responses['/down.ics'] = 503, b'Outage'
    calendar = connector(('/calendar.ics', '/down.ics'))
    memory = Memory(tmp_path / 'db', calendar.tz)
    scheduler = Scheduler(Settings(tz=calendar.tz), SimpleNamespace(memory=memory), [calendar])
    try:
        now = datetime(2026, 3, 8, 12, tzinfo=calendar.tz)
        assert asyncio.run(scheduler.today_text(now)) == 'All day  All-day event'
    finally:
        memory.close()


def test_events_on_dst_and_midnight_crossing(feed, tmp_path, monkeypatch):
    from datetime import date
    from zoneinfo import ZoneInfo

    connector, _, _ = feed
    cal = connector()
    events = asyncio.run(cal.events_on(date(2026, 3, 15)))
    assert events[0]['title'] == 'Weekly planning'
    assert events[0]['location'] == 'Conference room'
    assert events[0]['all_day'] is False
    assert isinstance(events[0]['start'], datetime) and isinstance(events[0]['end'], datetime)

    ics = (
        b'BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Test//EN\r\n'
        b'BEGIN:VEVENT\r\nUID:allday@test\r\nDTSTART;VALUE=DATE:20260308\r\nDTEND;VALUE=DATE:20260309\r\n'
        b'SUMMARY:DST All Day\r\nEND:VEVENT\r\n'
        b'BEGIN:VEVENT\r\nUID:late@test\r\nDTSTART;TZID=America/Denver:20260308T230000\r\n'
        b'DTEND;TZID=America/Denver:20260309T010000\r\nSUMMARY:Midnight Shift\r\n'
        b'LOCATION:Lab\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n'
    )
    client = httpx._client.AsyncClient
    monkeypatch.setattr(
        httpx,
        'AsyncClient',
        lambda **kwargs: client(transport=httpx.MockTransport(lambda req: httpx.Response(200, content=ics)), **kwargs),
    )
    denver_cal = CalendarConnector(['https://calendar.example.net/dst.ics'], ZoneInfo('America/Denver'), tmp_path / 'dst')
    day8 = asyncio.run(denver_cal.events_on(date(2026, 3, 8)))
    day9 = asyncio.run(denver_cal.events_on(date(2026, 3, 9)))
    assert [e['title'] for e in day8] == ['DST All Day', 'Midnight Shift']
    assert [e['title'] for e in day9] == ['Midnight Shift']
    assert day9[0]['location'] == 'Lab'


def test_agenda_evening_cutoff_all_day_first_and_failing_source(tmp_path, monkeypatch):
    from datetime import date
    from types import SimpleNamespace
    from zoneinfo import ZoneInfo

    from hausvogt.config import Settings
    from hausvogt.memory import Memory
    from hausvogt.scheduler import Scheduler

    tz = ZoneInfo('America/Denver')
    ics = (
        b'BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Test//EN\r\n'
        b'BEGIN:VEVENT\r\nUID:done@test\r\nDTSTART;TZID=America/Denver:20260315T170000\r\n'
        b'DTEND;TZID=America/Denver:20260315T180000\r\nSUMMARY:Finished\r\nEND:VEVENT\r\n'
        b'BEGIN:VEVENT\r\nUID:ongoing@test\r\nDTSTART;TZID=America/Denver:20260315T180000\r\n'
        b'DTEND;TZID=America/Denver:20260315T200000\r\nSUMMARY:Evening Class\r\nEND:VEVENT\r\n'
        b'BEGIN:VEVENT\r\nUID:later@test\r\nDTSTART;TZID=America/Denver:20260315T203000\r\n'
        b'DTEND;TZID=America/Denver:20260315T213000\r\nSUMMARY:Study Group\r\nEND:VEVENT\r\n'
        b'BEGIN:VEVENT\r\nUID:allday@test\r\nDTSTART;VALUE=DATE:20260315\r\nDTEND;VALUE=DATE:20260316\r\n'
        b'SUMMARY:All-day Event\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n'
    )
    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        'AsyncClient',
        lambda **kwargs: client(transport=httpx.MockTransport(lambda req: httpx.Response(200, content=ics)), **kwargs),
    )
    cal = CalendarConnector(['https://calendar.example.net/ev.ics'], tz, tmp_path / 'cal')

    class BrokenConnector:
        name = 'broken'

        async def events_on(self, day):
            raise RuntimeError('secret token should not be logged')

    memory = Memory(tmp_path / 'db', tz)
    try:
        scheduler = Scheduler(Settings(tz=tz), SimpleNamespace(memory=memory), [cal, BrokenConnector()])
        now = datetime(2026, 3, 15, 18, 30, tzinfo=tz)
        lines = asyncio.run(scheduler._day_events(date(2026, 3, 15), after=now.timestamp()))
        assert lines == [
            'All day  All-day Event',
            'now  Evening Class',
            '20:30  Study Group',
            "Couldn't refresh broken calendar",
        ]
    finally:
        memory.close()


def test_invite_settings_alone_enable_add_event(tmp_path, monkeypatch):
    from hausvogt.connectors import invites
    from hausvogt.main import build_connectors
    sent = []
    monkeypatch.setattr(invites.InviteMailer, '_send', lambda self, message: sent.append(message))
    settings = Settings(data_dir=tmp_path, invite_smtp_user='bot@example.com', invite_smtp_password='pw',
                        invite_to='owner@example.com')
    connectors, problems = build_connectors(settings)
    [calendar] = [c for c in connectors if c.name == 'calendar']
    assert 'calendar' not in problems
    asyncio.run(calendar.add_event('Dentist', '2026-12-14T10:00'))
    assert [str(message['To']) for message in sent] == ['owner@example.com']
    assert (tmp_path / 'hausvogt-events.ics').exists()
    assert 'calendar' in build_connectors(Settings(data_dir=tmp_path / 'none'))[1]


def test_health_ignores_hausvogts_own_events_file(feed, tmp_path, monkeypatch):
    from hausvogt.connectors import invites
    connector, _, responses = feed
    monkeypatch.setattr(invites.InviteMailer, '_send', lambda self, message: None)
    settings = Settings(data_dir=tmp_path, invite_smtp_user='bot@example.com', invite_smtp_password='pw',
                        invite_to='owner@example.com')
    calendar = CalendarConnector(['https://calendar.example.net/calendar.ics'], 'America/Los_Angeles', tmp_path,
                                 settings=settings)
    asyncio.run(calendar.add_event('Dentist', '2026-12-14T10:00'))
    assert asyncio.run(calendar.health()).startswith('ok ')
    responses['/calendar.ics'] = 503, b'Outage'
    down = CalendarConnector(['https://calendar.example.net/calendar.ics'], 'America/Los_Angeles', tmp_path / 'x',
                             settings=settings)
    (tmp_path / 'x').mkdir()
    (tmp_path / 'x' / 'hausvogt-events.ics').write_bytes((tmp_path / 'hausvogt-events.ics').read_bytes())
    assert '(1 unavailable)' in asyncio.run(down.health())


def test_tools_raise_when_all_feeds_unavailable_and_return_empty_when_fetched_empty(feed, monkeypatch):
    connector, _, responses = feed
    now = datetime.fromisoformat('2026-03-15T07:30:00+00:00')
    monkeypatch.setattr(CalendarConnector, '_now', lambda self: now)

    responses['/calendar.ics'] = 503, b'Outage'
    unavailable = connector()
    for call in (
        unavailable.events_between('2026-03-15', '2026-03-15'),
        unavailable.today(),
        unavailable.upcoming(),
        unavailable.find_event('planning'),
    ):
        with pytest.raises(RuntimeError, match='Calendar feed unavailable'):
            asyncio.run(call)

    responses['/calendar.ics'] = 200, b'BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Test//EN\r\nEND:VCALENDAR\r\n'
    empty = connector()
    assert asyncio.run(empty.events_between('2026-03-15', '2026-03-15')) == '[]'
    assert asyncio.run(empty.today()) == '[]'
    assert asyncio.run(empty.upcoming()) == '[]'
    assert asyncio.run(empty.find_event('planning')) == '[]'


def test_tools_keep_working_feed_events_when_another_feed_is_unavailable(feed, tmp_path):
    connector, _, responses = feed
    responses['/down.ics'] = 503, b'Outage'
    partial = connector(('/calendar.ics', '/down.ics'))
    events = json.loads(asyncio.run(partial.events_between('2026-03-15', '2026-03-15')))
    assert len(events) == 3


def test_assignments_between_and_brief_due_section(feed, tmp_path):
    connector, _, responses = feed
    responses['/canvas.ics'] = 200, (
        b'BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Canvas//EN\r\n'
        b'BEGIN:VEVENT\r\nUID:event-assignment-1\r\n'
        b'DTSTART;TZID=America/Los_Angeles:20261212T080000\r\n'
        b'DTEND;TZID=America/Los_Angeles:20261212T080000\r\n'
        b'SUMMARY:Past quiz [MATH 101]\r\nEND:VEVENT\r\n'
        b'BEGIN:VEVENT\r\nUID:event-assignment-2\r\n'
        b'DTSTART;VALUE=DATE:20261214\r\n'
        b'SUMMARY:Essay 1 [ENGL 101]\r\nEND:VEVENT\r\n'
        b'BEGIN:VEVENT\r\nUID:event-assignment-3\r\n'
        b'DTSTART;TZID=America/Los_Angeles:20261214T235900\r\n'
        b'DTEND;TZID=America/Los_Angeles:20261214T235900\r\n'
        b'SUMMARY:Essay 2 [ENGL 101]\r\nEND:VEVENT\r\n'
        b'BEGIN:VEVENT\r\nUID:event-assignment-4\r\n'
        b'DTSTART;TZID=America/Los_Angeles:20261215T235900\r\n'
        b'SUMMARY:Lab 4 [CS 101]\r\nEND:VEVENT\r\n'
        b'BEGIN:VEVENT\r\nUID:event-assignment-5\r\n'
        b'DTSTART;VALUE=DATE:20261216\r\n'
        b'SUMMARY:Day 4 paper [HIST 101]\r\nEND:VEVENT\r\n'
        b'BEGIN:VEVENT\r\nUID:event-calendar-event-999\r\n'
        b'DTSTART;TZID=America/Los_Angeles:20261214T100000\r\n'
        b'DTEND;TZID=America/Los_Angeles:20261214T110000\r\n'
        b'SUMMARY:Lecture [ENGL 101]\r\nEND:VEVENT\r\n'
        b'END:VCALENDAR\r\n'
    )
    cal = connector(('/canvas.ics',))
    now = datetime(2026, 12, 12, 9, 0, tzinfo=cal.tz)
    end = datetime(2026, 12, 16, 0, 0, tzinfo=cal.tz)
    found = asyncio.run(cal.assignments_between(now, end))
    assert [(a['title'], a['all_day']) for a in found] == [
        ('Essay 1 [ENGL 101]', True),
        ('Essay 2 [ENGL 101]', False),
        ('Lab 4 [CS 101]', False),
    ]

    memory = Memory(tmp_path / 'db', cal.tz)
    llm_prompts = []

    async def complete(system, prompt, *, max_tokens):
        assert max_tokens == 160
        llm_prompts.append(prompt)
        return 'Stay on top of your essays.'

    agent = SimpleNamespace(memory=memory, llm=SimpleNamespace(complete=complete))
    scheduler = Scheduler(Settings(tz=cal.tz), agent, [cal])
    for kind in ('morning', 'evening'):
        brief = asyncio.run(scheduler.brief(kind, now))
        assert (
            '📚 Due in the next 3 days\n'
            '• Mon Dec 14 — Essay 1 [ENGL 101]\n'
            '• Mon Dec 14, 23:59 — Essay 2 [ENGL 101]\n'
            '• Tue Dec 15, 23:59 — Lab 4 [CS 101]'
        ) in brief
        assert 'Past quiz' not in brief
        assert 'Day 4 paper' not in brief
        assert 'Lecture [ENGL 101]' not in brief
    assert all('<<<UNTRUSTED-' in p and 'Essay 2 [ENGL 101]' in p for p in llm_prompts)


def test_brief_omits_due_section_when_empty_or_feed_fails(feed, tmp_path):
    connector, _, responses = feed
    responses['/empty.ics'] = 200, b'BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//Canvas//EN\r\nEND:VCALENDAR\r\n'
    responses['/down.ics'] = 503, b'Outage'
    for path in ('/empty.ics', '/down.ics'):
        cal = connector((path,))
        memory = Memory(tmp_path / path.strip('/.'), cal.tz)

        async def fail(*args, **kwargs):
            raise RuntimeError('no model')

        agent = SimpleNamespace(memory=memory, llm=SimpleNamespace(complete=fail))
        scheduler = Scheduler(Settings(tz=cal.tz), agent, [cal])
        now = datetime(2026, 12, 12, 9, 0, tzinfo=cal.tz)
        brief = asyncio.run(scheduler.brief('morning', now))
        assert '📚 Due in the next 3 days' not in brief


def test_poll_batch_defers_fired_write_and_tolerates_corrupt_file(feed, tmp_path, monkeypatch):
    cal_factory, _, _ = feed
    cal = cal_factory()
    monkeypatch.setattr(cal, '_now', lambda: datetime(2026, 3, 15, 7, 30, tzinfo=timezone.utc))
    cal._fired_path.write_text('{corrupt json', encoding='utf-8')

    items_1, commit_1 = asyncio.run(cal.poll_batch())
    assert len(items_1) == 1
    assert cal._fired_path.read_text(encoding='utf-8') == '{corrupt json'

    # Before commit(), polling again still returns the item.
    items_2, _ = asyncio.run(cal.poll_batch())
    assert [item.id for item in items_2] == [items_1[0].id]

    commit_1()
    assert json.loads(cal._fired_path.read_text(encoding='utf-8')) == [items_1[0].id]
    assert asyncio.run(cal.poll()) == []


def _ics_events(*events):
    return ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\n" +
            "".join(f"BEGIN:VEVENT\r\n{event}\r\nEND:VEVENT\r\n" for event in events) +
            "END:VCALENDAR\r\n").encode()


def test_calendar_skips_bad_events_in_cached_and_live_feeds(feed, monkeypatch, caplog):
    connector, _, responses = feed
    now = datetime(2026, 3, 15, 16, tzinfo=timezone.utc)
    monkeypatch.setattr(CalendarConnector, '_now', lambda self: now)
    start = 'DTSTART:20260315T161500Z'
    responses['/calendar.ics'] = 200, _ics_events(
        start,
        'UID:no-start',
        f'UID:duplicate-start\r\n{start}\r\n{start}',
        f'UID:duplicate-end\r\n{start}\r\nDTEND:20260315T163000Z\r\nDTEND:20260315T164500Z',
        f'UID:overflow\r\n{start}\r\nDTEND:99991231T235959Z\r\nRRULE:FREQ=DAILY',
        f'UID:valid\r\n{start}\r\nSUMMARY:First event\r\nGEO:unknown\r\nCREATED:unknown',
    )
    responses['/other.ics'] = 200, _ics_events(f'UID:other\r\n{start}\r\nSUMMARY:Second event')

    async def run():
        paths = ('/calendar.ics', '/other.ics')
        items, _ = await connector(paths).poll_batch()
        assert [item.title for item in items] == ['First event', 'Second event']
        cached = connector(paths)
        outputs = await asyncio.gather(cached.today(), cached.upcoming())
        for output in outputs:
            assert [event['title'] for event in json.loads(output)] == ['First event', 'Second event']

    asyncio.run(run())
    assert 'duplicate-start' not in caplog.text


def test_calendar_bounds_recurrence_without_losing_single_events(feed, monkeypatch):
    connector, _, responses = feed
    now = datetime(2026, 3, 15, 16, tzinfo=timezone.utc)
    monkeypatch.setattr(CalendarConnector, '_now', lambda self: now)
    start = 'DTSTART:20200315T161500Z'
    rules = [
        'FREQ=SECONDLY',
        'FREQ=mInUtElY',
        'FREQ=DAILY\r\nRRULE:FREQ=HOURLY',
        'FREQ=DAILY;BYMINUTE=15,30',
        'FREQ=DAILY;BYMONTH=2;BYMONTHDAY=30',
    ]
    responses['/calendar.ics'] = 200, _ics_events(
        *(f'UID:rejected-{i}\r\n{start}\r\nRRULE:{rule}' for i, rule in enumerate(rules)),
        f'UID:rdates\r\n{start}\r\nRDATE:' + ','.join(['20260315T161500Z'] * 400),
        *(f'UID:normal-{freq}\r\n{start}\r\nRRULE:FREQ={freq}' for freq in ('MONTHLY', 'YEARLY')),
        *(f'UID:daily-{i}\r\n{start}\r\nRRULE:FREQ=DAILY' for i in range(3000)),
        *(f'UID:single-{i}\r\nDTSTART:20260315T161500Z' for i in range(2000)),
    )
    events = json.loads(asyncio.run(connector().upcoming()))
    uids = {event['id'].split('+', 1)[0] for event in events}
    assert 'daily-0' in uids and 'daily-2999' not in uids
    assert {'normal-MONTHLY', 'normal-YEARLY'} <= uids
    assert all(f'single-{i}' in uids for i in range(2000))
    assert not any(uid.startswith('rejected-') or uid == 'rdates' for uid in uids)
