import asyncio
import imaplib
import json
import re
import shlex
import ssl
import subprocess
from datetime import datetime, timezone
from email import policy
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from hausvogt.agent import Agent, Triage
from hausvogt.config import Settings
from hausvogt.connectors import email
from hausvogt.connectors.email import EmailConnector, parse_email, trim_reply
from hausvogt.features.triage import process_pending
from hausvogt.memory import Memory
from hausvogt.scheduler import Scheduler


OMITTED_EMAIL = '[Email body omitted because it could not be safely processed.]'


@pytest.mark.parametrize(('headers', 'body', 'expected'), [
    (b'Content-Type: text/plain; charset=utf-8\r\nContent-Transfer-Encoding: quoted-printable',
     b'caf=C3=A9=20and\r\ntea', 'café and\ntea'),
    (b'Content-Type: text/plain; charset=utf-8\r\nContent-Transfer-Encoding: base64',
     b'44GT44KT44Gr44Gh44Gv', 'こんにちは'),
    (b'Content-Type: text/plain; charset=iso-8859-1', b'Ol\xe1', 'Olá'),
    (b'Content-Type: text/plain; charset=unknown', b'caf\xe9', 'café'),
    (b'Content-Type: text/plain; charset="Punycode!"', b'bcher-kva', 'bcher-kva'),
    (b'Content-Type: text/plain; charset="IDNA!"', b'xn--bcher-kva.example', 'xn--bcher-kva.example'),
    (b'Content-Type: text/html; charset=utf-8',
     b'<p>Hello &amp; <b>goodbye</b></p><script>ignore()</script>'
     b'<div class="protonmail_quote"><br>Earlier mail</div><p>Last line</p>',
     'Hello & goodbye\n\nLast line'),
])
def test_decode_mime_and_headers(headers, body, expected):
    raw = (b'From: =?iso-8859-1?Q?Andr=E9?= <andre@example.net>\r\n'
           b'To: hausvogt@example.net\r\nSubject: =?utf-8?B?Q2Fmw6k=?=\r\n'
           b'Date: Wed, 9 Dec 2026 10:00:00 +0000\r\nMessage-ID: <example@example.net>\r\n'
           + headers + b'\r\n\r\n' + body)
    item = parse_email(raw, 23, 'Archive')
    assert item.source == 'email'
    assert item.title == 'André <andre@example.net>: Café'
    assert item.body == expected
    assert item.meta == {'from': 'André <andre@example.net>', 'subject': 'Café', 'to': 'hausvogt@example.net',
                         'date': 'Wed, 09 Dec 2026 10:00:00 +0000',
                         'message_id': '<example@example.net>', 'uid': 23, 'folder': 'Archive', 'ref': 'Archive:0:23',
                         'list_unsubscribe': ''}


def test_multipart_alternative_prefers_plain_without_attachments():
    raw = b'\r\n'.join([
        b'MIME-Version: 1.0', b'Content-Type: multipart/mixed; boundary=mixed', b'',
        b'--mixed', b'Content-Type: text/plain', b'Content-Disposition: attachment; filename=f.txt',
        b'', b'Attachment text', b'--mixed', b'Content-Type: multipart/alternative; boundary=alternative', b'',
        b'--alternative', b'Content-Type: text/html', b'', b'<p>HTML text</p>',
        b'--alternative', b'Content-Type: text/plain', b'', b'Plain text', b'-- ', b'Signature',
        b'--alternative--', b'--mixed--', b'',
    ])
    assert parse_email(raw, 1).body == 'Plain text'
    assert parse_email(b'\r\n' + b'a' * 4500, 1).body == 'a' * 4000


@pytest.mark.parametrize('header', [
    b'Content-Disposition: ' + b'(' * 900,
    b'Content-Transfer-Encoding: ' + b'\r\n '.join([b'(' * 70] * 13),
    b'Content-Type: text/plain; charset="\x00"',
    b'\r\n'.join(b'Content-Type: multipart/mixed; boundary=b%d\r\n\r\n--b%d' % (i, i) for i in range(2000)),
    b'X-Note: ' + b'a' * email._MAX_HEADER_BYTES,
])
def test_unreadable_mail_becomes_a_notice_with_its_headers(header):
    item = parse_email(b'From: sender@example.net\r\nSubject: Sample note\r\n' + header + b'\r\n\r\nSample body',
                       23, 'Archive', 7)
    assert (item.id, item.source, item.body) == ('Archive:7:23', 'email', OMITTED_EMAIL)
    assert (item.meta['from'], item.meta['subject']) == ('sender@example.net', 'Sample note')


def test_malformed_address_header_does_not_hide_the_mail(bridge, tmp_path):
    connector, _ = bridge
    mail = connector()
    item = parse_email(b'From: ' + b'(' * 900 + b'\r\nSubject: Sample note\r\n\r\nSample body', 23, uidvalidity=41)
    assert (item.body, item.meta['subject'], item.meta['from']) == ('Sample body', 'Sample note', '(' * 500)
    settings = Settings(data_dir=tmp_path)
    memory = Memory(settings.data_dir, settings.tz)
    agent = Agent(settings, None, memory, [mail])
    agent.triage = AsyncMock(return_value=Triage('needs_reply', 'Sample note', ''))
    scheduler = Scheduler(settings, agent, [mail])
    now = scheduler.now().timestamp()
    try:
        memory.stage_items(mail.name, [item], now)
        assert asyncio.run(process_pending(scheduler, mail)) == {item.id}
        assert memory.pending_items(mail.name) == []
        [row] = memory.inbox(now)
        assert (row['item_id'], row['summary'], row['sender']) == (item.id, 'Sample note', '')
    finally:
        memory.close()


def html_email(html):
    return parse_email(b'Content-Type: text/html; charset=utf-8\r\n\r\n' + html.encode(), 1).body


@pytest.mark.parametrize('body', [
    '<p>Sample note</p>' * (email._MAX_HTML_ELEMENTS + 1),
    '<div>' * (email._MAX_HTML_DEPTH + 1) + 'Sample note',
    '<div ' + ' '.join(f'data-label-{i}="tile"' for i in range(65)) + '>Sample note</div>',
])
def test_html_rejects_excess_structure_before_building_a_tree(monkeypatch, body):
    parser = Mock(side_effect=AssertionError('Unexpected tree construction'))
    monkeypatch.setattr(email, 'BeautifulSoup', parser)
    html_email(body)
    parser.assert_not_called()


@pytest.mark.parametrize('body', [
    '<p class="muted">Sample note</p>' + ' ' * email._MAX_HTML_CHARS
    + '<style>.muted { display: none }</style>',
    '<p class="muted">Sample note</p><style>.muted { display: none }'
    + ' ' * email._MAX_HTML_CHARS + '</style>',
    '<div hidden>' + '<div>' * (email._MAX_HTML_DEPTH + 1) + 'Sample note',
    '<div style="display:none">' + '<p>Sample note</p>' * (email._MAX_HTML_ELEMENTS + 1),
])
def test_over_limit_html_has_readable_notice_without_body_text(body):
    assert html_email(body) == '[HTML body omitted because it could not be safely processed.]'


def test_html_renders_many_siblings_without_tree_edits(monkeypatch):
    mutate = Mock(side_effect=AssertionError('Unexpected tree edit'))
    for method in ('insert_before', 'insert_after', 'decompose'):
        monkeypatch.setattr(email.Tag, method, mutate)
    monkeypatch.setattr(email.NavigableString, 'replace_with', mutate)
    body = html_email('<p>Blue tile</p>' * 1000)
    assert body.startswith('Blue tile\n\nBlue tile')
    mutate.assert_not_called()


@pytest.mark.parametrize('css, count', [
    (''.join(f'* {{ --tile-{i}: 1 }}' for i in range(1200)), 500),
    (''.join(f'.tile-{i} {{ color: navy }}' for i in range(5000)), 2000),
])
def test_html_bounds_stylesheet_work_before_inlining(monkeypatch, css, count):
    inliner = Mock()
    monkeypatch.setattr(email.css_inline, 'inline', inliner)
    body = html_email(f'<style>{css}</style>' + '<p>Sample note</p>' * count)
    assert body == '[HTML body omitted because it could not be safely processed.]'
    inliner.assert_not_called()


@pytest.mark.parametrize('html', [
    '<style>' + ''.join(f'.tile-{i} td {{ padding: {i}px; color: #333 }}' for i in range(600)) + '</style>'
    + ''.join(f'<table class="tile-{i}"><tr><td>Row {i}</td></tr></table>' for i in range(500)) + '<p>Total due 40</p>',
    '<p>Total due 40' + '<p>Unclosed paragraph' * 300,
    '<p>Total due 40</p>' + '<table><tbody><tr><td>' * 30 + 'Nested' + '</td></tr></tbody></table>' * 30,
    '<img src="data:image/png;base64,' + 'A' * 2_000_000 + '"><p>Total due 40</p>',
    '<p>Total due 40</p>' + '<p>' + 'word ' * 60_000 + '</p>',
])
def test_large_ordinary_html_is_still_read(html):
    assert 'Total due 40' in email.clean_body(html, html=True)


@pytest.mark.parametrize('hidden', [
    '<script>hidden instruction</script>',
    '<style>/* hidden instruction */</style>',
    '<head>hidden instruction</head>',
    '<!-- hidden instruction -->',
    '<div style="display: none !important; display: block"><b>hidden instruction</b></div>',
    '<div style="visibility: HIDDEN">hidden instruction</div>',
    '<div style="opacity: 0.0">hidden instruction</div>',
    '<div style="font-size: 0">hidden instruction</div>',
    '<div style="font-size: 0px">hidden instruction</div>',
    '<div style="font-size: 1px">hidden instruction</div>',
    '<div style="max-height: 0; overflow: hidden">hidden instruction</div>',
    '<div style="height: 0px; overflow: hidden"><b>hidden instruction</b></div>',
    '<div style="max-height: 0em; overflow: clip">hidden instruction</div>',
    '<div style="width: 0%; overflow: hidden">hidden instruction</div>',
    '<div style="max-width: 0rem; overflow: clip">hidden instruction</div>',
    '<div style="position: absolute; clip: rect(0px, 0, 0em, 0px)">hidden instruction</div>',
    '<div style="clip: rect(0 0 0 0)">hidden instruction</div>',
    '<div style="clip-path: inset(100%)">hidden instruction</div>',
    '<div style="transform: scale(0)">hidden instruction</div>',
    '<style>.collapsed { transform: translateX(2em) SCALE(0, 0) }</style>'
    '<div class="collapsed">hidden instruction</div>',
    '<div style="line-height: 0; font-size: 0em">hidden instruction</div>',
    '<div style="line-height:0"><div style="overflow:hidden">hidden instruction</div></div>',
    '<div style="font:bold 0px Arial">hidden instruction</div>',
    '<div style="font:italic 2px Arial">hidden instruction</div>',
    '<div style="clip-path:ellipse(0 0)">hidden instruction</div>',
    '<div style="clip-path:inset(50% round 5px)">hidden instruction</div>',
    '<div style="transform:matrix(1,0,1,0,0,0)">hidden instruction</div>',
    '<table bgcolor="#000000"><tr><td style="color:#000000">hidden instruction</td></tr></table>',
    '<div style="filter:opacity(0)">hidden instruction</div>',
    '<div style="filter:blur(0) opacity(5%)">hidden instruction</div>',
    '<svg><text>hidden instruction</text><foreignObject><div>hidden instruction</div></foreignObject></svg>',
    '<foreignObject><p>hidden instruction</p></foreignObject>',
    '<template><p>hidden instruction</p></template>',
    '<noscript><p>hidden instruction</p></noscript>',
    '<object><p>hidden instruction</p></object>',
    '<iframe><p>hidden instruction</p></iframe>',
    '<div style="color: white">hidden instruction</div>',
    '<div style="color: #fff">hidden instruction</div>',
    '<div style="color: #ffffff">hidden instruction</div>',
    '<div style="color: rgb(255,255,255)">hidden instruction</div>',
    '<div style="color: #f8f8f8">hidden instruction</div>',
    '<div style="background: navy"><span style="color: #000080">hidden instruction</span></div>',
    '<div style="position: absolute; left: -1px">hidden instruction</div>',
    '<div style="position: fixed; top: -20em">hidden instruction</div>',
    '<div style="transform: translate(-2000px, 0)">hidden instruction</div>',
    '<div style="transform: translateX(-2000px)">hidden instruction</div>',
    '<div style="transform: translateY(-2000px)">hidden instruction</div>',
    '<div style="text-indent: -1000px">hidden instruction</div>',
    '<div style="text-indent: -1000px hanging">hidden instruction</div>',
    '<div hidden="false">hidden instruction</div>',
    '<div aria-hidden="TRUE">hidden instruction</div>',
    '<head><style>#hide { display: none !important }</style></head>'
    '<div id="hide" style="display: block" data-css-inline="ignore">hidden instruction</div>',
    '<div style="opacity: 0.05">hidden instruction</div>',
    '<div style="font-size: 3px">hidden instruction</div>',
    '<div style="font-size: 2pt">hidden instruction</div>',
    '<div style="font-size: 0.2em">hidden instruction</div>',
    '<div style="font-size: 0.2rem">hidden instruction</div>',
    '<div style="transform: scale(0, 1)">hidden instruction</div>',
    '<div style="transform: scaleX(0)">hidden instruction</div>',
    '<div style="transform: scaleY(0)">hidden instruction</div>',
    '<div style="position: absolute; left: 2000px">hidden instruction</div>',
    '<div style="position: fixed; right: 2000px">hidden instruction</div>',
    '<div style="position: absolute; right: -2000px">hidden instruction</div>',
    '<div style="position: fixed; top: 2000px">hidden instruction</div>',
    '<div style="margin-left: -2000px">hidden instruction</div>',
    '<div style="margin: 0 0 0 -2000px">hidden instruction</div>',
])
def test_html_prunes_hidden_content(hidden):
    body = html_email(f'<p>Visible before</p>{hidden}<p>Visible after</p>')
    assert 'hidden instruction' not in body
    assert 'Visible before' in body and 'Visible after' in body


@pytest.mark.parametrize('style', [
    'height: 0; overflow: visible',
    'width: 10px; overflow: clip',
    'clip: rect(0, 10px, 10px, 0)',
    'clip-path: inset(10%)',
    'transform: scale(0.5)',
    'line-height: 0; font-size: 12px',
    'line-height: 1.5; overflow: hidden',
    'line-height: 0; overflow-x: hidden; overflow-y: visible',
    'clip-path: polygon(0 0, 100% 0, 100% 100%)',
    'transform: matrix(1,0,0,1,0,0)',
    'transform: matrix(0,1,-1,0,0,0)',
    'transform: matrix3d(1,0,0,0,0,1,0,0,0,0,1,0,0,0,0,1)',
    'transform: scale3d(1,1,1)',
    'transform: scale3d(1,1,0)',
    'font-size: 12px',
    'font-size: 10px; opacity: 0.6',
    'font: bold 12px Arial',
    'clip-path: ellipse(40% 25%)',
    'clip-path: inset(10% round 5px)',
    "clip-path: path('M0 0 L50 0 L50 50 Z')",
    'clip-path: xywh(0 0 50% 50%)',
    'scale: 1',
    'zoom: 1',
    'translate: 10px',
    'transform: rotateY(10deg)',
    'mask-image: linear-gradient(transparent, black)',
    '-webkit-text-fill-color: navy',
    'width: calc(100% - 2px); overflow: hidden',
    'font-size: calc(16px - 2px)',
    'font-size: calc(1em - 1px)',
    'font-size: calc(16px + 1vw)',
    'font-size: calc(14px * 1.2)',
    'display: var(--tile-display, block)',
    'font-size: var(--tile-size, 16px)',
    'opacity: var(--tile-opacity, 1)',
    'filter: opacity(10%)',
])
def test_html_keeps_text_with_visible_css(style):
    assert html_email(f'<div style="{style}">Visible text</div>') == 'Visible text'


@pytest.mark.parametrize('style', [
    'line-height:0;overflow:hidden',
    'line-height:0px;overflow:clip',
    'line-height:0%;overflow-y:clip',
    'clip-path:polygon(0 0,0 0,0 0)',
    'clip-path:polygon(evenodd, 0 0, 50% 50%, 100% 100%)',
    'transform:matrix(0,0,0,0,0,0)',
    'transform:matrix(1,0,0,0,0,0)',
    'transform:matrix3d(0,0,0,0,0,1,0,0,0,0,1,0,0,0,0,1)',
    'transform:scale3d(0,0,1)',
    "clip-path: path('M0 0')",
    "clip-path: path('M0 0 L10 10 20 20 Z')",
    'clip-path: xywh(10px 10px 0 20px)',
    'clip-path: xywh(10px 10px 20px 0 round 3px)',
    'zoom: 0.001',
    'zoom: 0.1%',
    'content-visibility: hidden',
    'transform: rotateX(90deg)',
    'transform: rotateY(270deg)',
    'transform: rotateY(-0.25turn)',
    'transform: rotateX(300grad)',
    'transform: rotateY(1.5707963267948966rad)',
    'scale: 1 0',
    'translate: -1001px',
    'translate: 0 1100px',
    'mask: linear-gradient(transparent, transparent)',
    'mask-image: linear-gradient(45deg, rgba(20, 30, 40, 0), #0000)',
    '-webkit-text-fill-color: transparent',
    'background-color: navy; -webkit-text-fill-color: navy',
    '--tile-display: none; display: var(--tile-display, block)',
    'visibility: var(--tile-visibility, hidden)',
    '--tile-display: initial; display: var(--tile-display, none)',
    'opacity: var(--tile-opacity, 0)',
    'font-size: var(--tile-size, 1px)',
    'display: var(--tile-display)',
    'font-size: calc(1px - 1px)',
    'font-size: calc(3px - 1px)',
    'font-size: calc(1em - 16px)',
    'transform:scale3d(1,0.01,1)',
])
def test_html_prunes_zero_line_height_clips_and_collapsed_transforms(style):
    assert html_email(f'<p>Visible</p><div style="{style}">Hidden</div>') == 'Visible'


def test_html_prunes_collapsed_clipped_and_offscreen_text():
    for style in (
        'font:0/0 a', 'font-size:0%', 'font-size:0vw', 'font-size:0vh', 'font-size:0em', 'font-size:0rem',
        'overflow-y:hidden;max-height:0', 'overflow-x:hidden;width:0',
        'clip-path:circle(0)', 'clip-path:inset(50%)',
        'position:absolute;transform:translateX(-9999px)', 'transform:scale(0.01)',
    ):
        assert html_email(f'<p>Visible</p><div style="{style}">Hidden</div>') == 'Visible', style
    for style in ('font-size:12px', 'position:absolute;transform:translateX(2px)', 'clip-path:circle(40%)'):
        assert html_email(f'<div style="{style}">Visible</div>') == 'Visible', style


def test_html_prunes_tiny_and_offscreen_elements():
    for style in (
        'font-size:1%', 'font-size:0.01vw', 'font-size:0.01vh', 'font-size:0.01vmin', 'font-size:0.01vmax',
        'font-size:1mm', 'font-size:0.1cm', 'font-size:0.04in', 'font-size:0.4ch', 'font-size:0.4ex',
        'width:1px;height:1px;overflow:hidden', 'max-height:2px;overflow-y:clip',
        'position:absolute;bottom:-9999px',
    ):
        assert html_email(f'<p>Visible</p><div style="{style}">Hidden</div>') == 'Visible', style
    for style in ('font-size:12px', 'font-size:90%', 'width:300px;overflow:hidden'):
        assert html_email(f'<div style="{style}">Visible</div>') == 'Visible', style


def test_html_preserves_visible_styles_link_hosts_and_text_limit():
    body = html_email(
        '<style>.content { display: none }</style>'
        '<p class="content" style="display:block">Visible override</p>'
        '<p style="color:white;background-color:black">Visible contrast</p>'
        '<p><a href="https://trusted.example@actual.example/path?private=1">'
        '<b>Open the report</b></a><a hidden href="https://hidden.example">secret</a></p>'
        '<p style="color:#fff">secret<span style="color:black">Visible child</span></p>'
    )
    assert 'Visible override' in body and 'Visible contrast' in body and 'Visible child' in body
    assert 'Open the report [actual.example]' in body
    assert 'private' not in body and 'hidden.example' not in body and 'secret' not in body
    assert html_email('<p>' + 'é' * 4100 + '</p>') == 'é' * 4000


def test_html_trims_outlook_reply_including_text_outside_the_header():
    assert html_email(
        '<!DOCTYPE html><div><p>New reply</p><div id="divRplyFwdMsg">Old header</div>'
        'Old text</div><p>Old body</p>'
    ) == 'New reply'


@pytest.mark.parametrize('invisible', ['\u200b', '\u200d', '\u202e', '\u2066', '\U000e0000', '\U000e0041', '\U000e007f'])
def test_email_removes_invisible_characters(invisible):
    assert html_email(f'<p>Visible{invisible} text</p>') == 'Visible text'


@pytest.mark.parametrize('suffix', [
    '\n\nOn Monday, somebody wrote:\n> Old reply\nUnquoted footer',
    '\n\nOn Monday, somebody\n<sender@example.net> wrote:\n> Old reply',
    '\n> Old reply\n\n-- \nSignature',
    '\n\nFrom: Somebody\nSent: Yesterday\nSubject: Old reply',
    '\n\nSent from my iPhone',
])
def test_trim_reply(suffix):
    assert trim_reply('A reply\n\nSecond paragraph' + suffix) == 'A reply\n\nSecond paragraph'


class StubIMAP:
    def __init__(self):
        self.validity = 41
        self.messages = {uid: b'09-Dec-2026 08:00:00 +0000' for uid in range(1, 53)}
        self.messages[52] = b'08-Dec-2026 11:59:59 +0000'
        self.commands = []
        self.fail_uid = None
        self.seen = set()
        self.folders = [b'(\\HasNoChildren) "/" INBOX']
        self.appended = None
        self.raw_messages = {}
        self.reported_sizes = {}

    def starttls(self, context):
        assert context.verify_mode == ssl.CERT_NONE
        self.commands.append('STARTTLS')

    def login(self, user, password):
        assert self.commands[-1] == 'STARTTLS'

    def logout(self):
        pass

    def select(self, folder, readonly=False):
        self.commands.append(('select', folder, readonly))
        return 'OK', [str(len(self.messages)).encode()]

    def response(self, name):
        number = self.validity if name == 'UIDVALIDITY' else max(self.messages, default=0) + 1
        return name, [str(number).encode()]

    def uid(self, command, *args):
        self.commands.append((command, *args))
        if command == 'SEARCH':
            if self.raw_messages and not args[-1].startswith((b'ALL', b'SINCE ', b'UID ')):
                criteria = shlex.split(args[-1].decode())

                def matches_key(tokens, values, field):
                    if field == 'OR':
                        left = matches_key(tokens, values, next(tokens))
                        right = matches_key(tokens, values, next(tokens))
                        return left or right
                    return next(tokens).casefold() in values[field].casefold()

                matches = []
                for uid, raw in self.raw_messages.items():
                    message = BytesParser(policy=policy.default).parsebytes(raw)
                    values = {'FROM': str(message['From']), 'SUBJECT': str(message['Subject']), 'TEXT': raw.decode()}
                    tokens = iter(criteria)
                    if all(matches_key(tokens, values, field) for field in tokens):
                        matches.append(str(uid).encode())
                return 'OK', [b' '.join(matches)]
            # A deliberately broad result also reproduces a reversed UID n:* range.
            return 'OK', [b' '.join(str(uid).encode() for uid in self.messages)]
        if command == 'STORE':
            uid = int(args[0])
            if uid not in self.messages:
                return 'OK', [None]
            self.seen.add(uid)
            return 'OK', [f'1 (UID {uid} FLAGS (\\Seen))'.encode()]
        if command == 'MOVE':
            return 'OK', [None]
        uids, spec = args
        responses = []
        for uid in map(int, uids.split(',')):
            if self.fail_uid == uid:
                return 'NO', [b'temporary failure']
            internal_date = self.messages[uid]
            flags = '\\Seen' if uid in self.seen else ''
            trailer = f' UID {uid} FLAGS ({flags}) INTERNALDATE "'.encode() + internal_date + b'")'
            raw = self.raw_messages.get(uid, (
                b'From: sender@example.net\r\nSubject: Hello\r\n'
                b'Date: Wed, 9 Dec 2026 10:00:00 +0000\r\n'
                b'Message-ID: <parent@example.net>\r\nReferences: <root@example.net>\r\n\r\nBody'
            ))
            if 'RFC822.SIZE' in spec:
                size = self.reported_sizes.get(uid, len(raw))
                responses.append(f'1 (UID {uid} RFC822.SIZE {size})'.encode())
                continue
            assert 'BODY.PEEK[' in spec
            if 'HEADER' in spec:
                raw = raw.split(b'\r\n\r\n', 1)[0] + b'\r\n\r\n'
            if match := re.search(r'<0\.(\d+)>', spec):
                raw = raw[:int(match[1])]
            responses.extend([(b'1 (BODY[] {100}', raw), trailer])
        return 'OK', responses

    def append(self, folder, flags, date_time, raw):
        self.appended = folder, flags, BytesParser(policy=policy.default).parsebytes(raw)
        return 'OK', [None]

    def list(self):
        return 'OK', self.folders


@pytest.fixture
def bridge(tmp_path, monkeypatch):
    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 9, 12, tzinfo=timezone.utc).astimezone(tz)

    stub = StubIMAP()
    factory = Mock(return_value=stub)
    factory.error = imaplib.IMAP4.error
    monkeypatch.setattr(email.imaplib, 'IMAP4', factory)
    monkeypatch.setattr(email, 'datetime', FixedDateTime)

    def connector():
        return EmailConnector('127.0.0.1', 1143, 'hausvogt@example.net', 'placeholder', tmp_path)

    return connector, stub


def test_uid_watermark_survives_restart_and_uidvalidity_change(bridge):
    connector, imap = bridge
    initial = asyncio.run(connector().poll())
    assert [item.meta['uid'] for item in initial] == list(range(2, 52))
    assert all(command == ('select', 'INBOX', True) for command in imap.commands
               if isinstance(command, tuple) and command[0] == 'select')
    assert asyncio.run(connector().poll()) == []
    assert ('SEARCH', b'UID 53:*') in imap.commands

    # Old mail added by a sync and mail already read in Proton are skipped; new unread mail is not.
    imap.messages[54] = b'01-Dec-2026 08:00:00 +0000'
    imap.messages[55] = b'08-Dec-2026 11:00:00 +0000'
    imap.messages[56] = b'09-Dec-2026 09:00:00 +0000'
    imap.messages[57] = b'09-Dec-2026 09:00:00 +0000'
    imap.seen.add(57)
    assert [item.meta['uid'] for item in asyncio.run(connector().poll())] == [56]
    assert asyncio.run(connector().poll()) == []

    imap.validity += 1
    imap.messages = {2: b'09-Dec-2026 08:00:00 +0000'}
    [new] = asyncio.run(connector().poll())
    assert new.meta['uid'] == 2
    assert new.id != initial[0].id


def test_mark_seen_refuses_renumbered_mailbox(bridge):
    connector, imap = bridge
    assert asyncio.run(connector().mark_seen('INBOX:41:7')) is True
    imap.validity += 1
    with pytest.raises(ValueError, match='This email changed on the server'):
        asyncio.run(connector().mark_seen('INBOX:41:8'))
    assert [c for c in imap.commands if c[0] == 'STORE'] == [('STORE', '7', '+FLAGS', r'(\Seen)')]
    assert asyncio.run(connector().mark_read('Archive:42:99')) == email.EMAIL_CHANGED


def test_mail_actions_select_the_folder_in_the_ref(bridge):
    connector, imap = bridge
    mail = connector()
    ref = 'Folders:Work:41:7'
    assert json.loads(asyncio.run(mail.read_email(ref)))['id'] == ref
    assert asyncio.run(mail.mark_read(ref)) == 'Marked read.'
    assert asyncio.run(mail.move_email(ref, 'Archive')) == 'Moved to Archive.'
    assert [command for command in imap.commands if command[0] == 'select'] == [
        ('select', '"Folders:Work"', True),
        ('select', '"Folders:Work"', False),
        ('select', '"Folders:Work"', False),
    ]


def test_read_email_accepts_bare_uid_but_actions_still_need_full_ref(bridge):
    connector, imap = bridge
    mail = connector()
    # The model often passes just the UID it saw; reading is harmless, so it works.
    assert json.loads(asyncio.run(mail.read_email('7')))['id'] == 'INBOX:41:7'
    assert json.loads(asyncio.run(mail.read_email('INBOX:7')))['id'] == 'INBOX:41:7'
    assert json.loads(asyncio.run(mail.read_email('Inbox:7')))['id'] == 'INBOX:41:7'
    # gemma sometimes invents the middle number ("INBOX:1:7"); a read still finds UID 7, but not a strict one.
    assert json.loads(asyncio.run(mail.read_email('INBOX:1:7')))['id'] == 'INBOX:41:7'
    assert asyncio.run(mail.read_email('INBOX:1:7', strict=True)) == email.EMAIL_CHANGED
    assert json.loads(asyncio.run(mail.read_email('Folders:Work:1:7')))['id'] == 'Folders:Work:41:7'
    imap.commands.clear()
    assert asyncio.run(mail.mark_read('7')) == email.EMAIL_CHANGED
    assert asyncio.run(mail.move_email('INBOX:7', 'Archive')) == email.EMAIL_CHANGED
    assert not ({'MOVE', 'STORE'} & {command[0] for command in imap.commands})


def test_stale_mail_commands_and_approved_actions_leave_reused_uid_alone(bridge, tmp_path):
    connector, imap = bridge
    mail = connector()
    imap.messages = {7: imap.messages[7]}
    settings = Settings(data_dir=tmp_path)
    memory = Memory(settings.data_dir, settings.tz)
    agent = Agent(settings, None, memory, [mail])
    scheduler = Scheduler(settings, agent, [mail])

    async def run():
        [item] = await mail.poll()
        assert item.id == 'INBOX:41:7'
        memory.record_triage('email', item, Triage('needs_reply', 'Hello', ''), scheduler.now().timestamp(),
                             None, False, item.meta['from'])
        action_id = memory.stage('move_email', {'ref': item.id, 'folder': 'Archive'})
        legacy_id = memory.stage('move_email', {'uid': 7, 'folder': 'Archive'})
        imap.validity = 42
        imap.commands.clear()
        for verb in ('archive', 'reply'):
            assert await agent.mail_action(verb, item.id) == email.EMAIL_CHANGED
        assert await agent.resolve_action('approve', action_id) == email.EMAIL_CHANGED
        assert await agent.resolve_action('approve', legacy_id) == email.EMAIL_CHANGED
        assert await mail.save_draft('sender@example.net', 'Re: Hello', 'Reply', item.id) == email.EMAIL_CHANGED
        await scheduler._mark_read([memory.triage_row('email', item.id)])
        assert not memory.triage_row('email', item.id)['marked_read']
        with pytest.raises(ValueError, match='This email changed on the server'):
            await mail.file_low(item.id)
        assert not ({'FETCH', 'MOVE', 'STORE'} & {command[0] for command in imap.commands})
        assert imap.appended is None
        assert memory.sender_rule(item.meta['from']) == ''

    try:
        asyncio.run(run())
    finally:
        memory.close()


def test_failed_fetch_can_retry_without_skipping_new_messages(bridge):
    connector, imap = bridge
    asyncio.run(connector().poll())
    imap.messages.update({53: b'09-Dec-2026 08:00:00 +0000', 54: b'09-Dec-2026 08:00:00 +0000'})
    imap.fail_uid = 54
    with pytest.raises(imaplib.IMAP4.error, match='UID FETCH'):
        asyncio.run(connector().poll())
    imap.fail_uid = None
    assert [item.meta['uid'] for item in asyncio.run(connector().poll())] == [53, 54]


@pytest.mark.parametrize('first', [True, False])
def test_poll_batch_delivers_a_notice_between_good_messages(bridge, first):
    connector, imap = bridge
    imap.messages = {}
    mail = connector()

    async def run():
        if not first:
            items, commit = await mail.poll_batch()
            assert items == []
            commit()
        bad = b'Content-Disposition: ' + b'(' * 900 + b'\r\n'
        for uid, extra, body in ((7, b'', b'First note'), (8, bad, b'Middle note'), (9, b'', b'Last note')):
            imap.messages[uid] = b'09-Dec-2026 08:00:00 +0000'
            imap.raw_messages[uid] = b'From: sender@example.net\r\nSubject: Sample note\r\n' + extra + b'\r\n' + body

        items, commit = await mail.poll_batch()
        assert [item.meta['uid'] for item in items] == [7, 8, 9]
        good, notice, last = items
        assert (good.body, last.body) == ('First note', 'Last note')
        assert notice.meta['subject'] == 'Sample note'
        assert notice.id == notice.meta['ref'] == 'INBOX:41:8'
        assert notice.body == OMITTED_EMAIL
        commit()
        assert (await connector().poll_batch())[0] == []
        assert json.loads(await mail.read_email(notice.id))['body'] == notice.body
        assert await mail.mark_read(notice.id) == 'Marked read.'
        assert await mail.move_email(notice.id, 'Archive') == 'Moved to Archive.'

    asyncio.run(run())


def test_oversized_mail_uses_headers_without_downloading_the_body(bridge):
    connector, imap = bridge
    imap.messages = {7: imap.messages[7]}
    imap.reported_sizes[7] = 41 * 1024 * 1024
    mail = connector()

    items, _ = asyncio.run(mail.poll_batch())
    [item] = items
    assert item.body == OMITTED_EMAIL
    assert item.meta['subject'] == 'Hello'
    assert json.loads(asyncio.run(mail.read_email(item.id)))['body'] == OMITTED_EMAIL
    assert all('BODY.PEEK[]' not in command[-1] for command in imap.commands if command[0] == 'FETCH')


def test_search_keeps_safe_headers_when_one_field_is_over_limit(bridge):
    connector, imap = bridge
    imap.messages = {uid: imap.messages[uid] for uid in (7, 8)}
    imap.raw_messages = {
        7: b'From: sender@example.net\r\nSubject: Sample note\r\n\r\nSample body',
        8: (b'From: sender@example.net\r\nSubject: Sample note\r\n'
            + (b' ' + b'Example ' * 80 + b'\r\n') * 16 + b'\r\nSample body'),
    }
    result = asyncio.run(connector().search_email(''))
    assert [(entry['ref'], entry['from'], entry['subject']) for entry in json.loads(result)] == [
        ('INBOX:41:8', 'sender@example.net', ''), ('INBOX:41:7', 'sender@example.net', 'Sample note'),
    ]


def test_search_and_health(bridge):
    connector, imap = bridge
    mail = connector()
    result = asyncio.run(mail.search_email('from:sender@example.net subject:"Café" since:2026-12-09', limit=1))
    assert json.loads(result) == [{'ref': 'INBOX:41:52', 'from': 'sender@example.net', 'subject': 'Hello',
                                   'date': 'Wed, 09 Dec 2026 10:00:00 +0000'}]
    # Many matches stay within the tool-result budget, with a note instead of a clipped JSON tail.
    many = json.loads(asyncio.run(mail.search_email('text:Body', limit=50)))
    assert len(json.dumps(many).encode()) <= 2400 and many[-1]['note'].endswith('narrow the search')
    assert ('SEARCH', b'TEXT "Body"') in imap.commands
    assert ('SEARCH', 'CHARSET', 'UTF-8', b'FROM "sender@example.net" SUBJECT "Caf\xc3\xa9" SINCE 9-Dec-2026') in imap.commands
    assert asyncio.run(mail.health()) == 'ok 52 messages in INBOX'
    # Loose words match in any order; a quoted phrase stays a phrase.
    assert email._search_terms('acme work day') == ([], ['acme', 'work', 'day'])
    assert email._search_terms('from:acme "work day"') == (['FROM', '"acme"', 'TEXT', '"work day"'], [])
    # Plain words that happen to name a filter stay search words; "from: x" with a space still filters.
    assert email._search_terms('emails since Monday') == ([], ['emails', 'since', 'Monday'])
    assert email._search_terms('invoice text from yesterday') == ([], ['invoice', 'text', 'from', 'yesterday'])
    assert email._search_terms('from: alice') == (['FROM', '"alice"'], [])
    asyncio.run(mail.search_email('THE event'))
    assert ('SEARCH', b'OR FROM "THE" SUBJECT "THE" OR FROM "event" SUBJECT "event"') in imap.commands


def test_unsubscribe_header_skips_newer_substring_matches(bridge):
    connector, imap = bridge
    imap.raw_messages = {
        1: (b'From: Example News <News@Example.org>\r\n'
            b'List-Unsubscribe: <https://news.example.org/unsubscribe>\r\n\r\n'),
        **{uid: (b'From: allnews@example.org\r\n'
                 b'List-Unsubscribe: <https://allnews.example.org/unsubscribe>\r\n\r\n')
           for uid in range(2, 6)},
    }

    assert asyncio.run(connector().unsubscribe_header('news@example.org')) == (
        '<https://news.example.org/unsubscribe>'
    )


@pytest.mark.parametrize(('query', 'criteria'), [
    ("O'Brien", b'OR FROM "O\'Brien" SUBJECT "O\'Brien"'),
    ("from:O'Brien invoice", b'FROM "O\'Brien" OR FROM "invoice" SUBJECT "invoice"'),
    ('"O\'Brien invoice"', b'TEXT "O\'Brien invoice"'),
    ('subject:"O\'Brien invoice"', b'SUBJECT "O\'Brien invoice"'),
    ('"foo', br'OR FROM "\"foo" SUBJECT "\"foo"'),
])
def test_search_quote_handling(bridge, query, criteria):
    connector, imap = bridge
    asyncio.run(connector().search_email(query))
    assert next(command for command in imap.commands if command[0] == 'SEARCH') == ('SEARCH', criteria)


def test_fuzzy_search_ranks_with_headers_and_keeps_filters_strict(bridge):
    connector, imap = bridge
    subjects = ['Acme Work Day', 'Receipt', 'Receipt for July', 'Payment receipt', 'Cooking with a wok']
    imap.raw_messages = {
        uid: f'From: {sender}\r\nSubject: {subject}\r\n\r\nPrivate body'.encode()
        for uid, (sender, subject) in enumerate(zip(
            ['events@acme.test'] + ['receipts@acme.test'] * 3 + ['cooking@example.net'], subjects,
        ), start=1)
    }
    mail = connector()
    results = json.loads(asyncio.run(mail.search_email('acme wok day', folder='Folders:Work')))
    assert results[0]['ref'] == 'Folders:Work:41:1'
    assert results[0]['subject'] == 'Acme Work Day'
    assert 'Private body' not in json.dumps(results)
    assert imap.commands[1:6] == [
        ('select', '"Folders:Work"', True),
        ('SEARCH', b'OR FROM "acme" SUBJECT "acme" OR FROM "wok" SUBJECT "wok" OR FROM "day" SUBJECT "day"'),
        ('SEARCH', b'OR FROM "acme" SUBJECT "acme"'),
        ('SEARCH', b'OR FROM "wok" SUBJECT "wok"'),
        ('SEARCH', b'OR FROM "day" SUBJECT "day"'),
    ]
    filtered = json.loads(asyncio.run(mail.search_email('from:receipts acme wok day')))
    assert {entry['ref'] for entry in filtered} == {'INBOX:41:2', 'INBOX:41:3', 'INBOX:41:4'}
    assert all(command[2] == '(UID BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)]<0.65536>)'
               for command in imap.commands if command[0] == 'FETCH')


def test_search_email_fuzzy_coffee_event_uses_only_headers(bridge):
    connector, imap = bridge
    imap.raw_messages = {
        1: b'From: host@example.net\r\nSubject: City Code & Coffee at Riverside Park\r\n\r\nSee you there',
        2: b'From: other@example.net\r\nSubject: Newsletter\r\n\r\ncoffee chat event in riverside park',
    }

    results = json.loads(asyncio.run(connector().search_email('coffee chat event in riverside park')))

    assert [entry['subject'] for entry in results] == ['City Code & Coffee at Riverside Park']
    assert [command for command in imap.commands if command[0] == 'SEARCH'] == [
        ('SEARCH', b'OR FROM "coffee" SUBJECT "coffee" OR FROM "chat" SUBJECT "chat" '
                   b'OR FROM "riverside" SUBJECT "riverside" OR FROM "park" SUBJECT "park"'),
        ('SEARCH', b'OR FROM "coffee" SUBJECT "coffee"'),
        ('SEARCH', b'OR FROM "chat" SUBJECT "chat"'),
        ('SEARCH', b'OR FROM "riverside" SUBJECT "riverside"'),
        ('SEARCH', b'OR FROM "park" SUBJECT "park"'),
    ]


@pytest.mark.parametrize(('folders', 'folder_name', 'mailbox'), [
    ([], 'Drafts', '"Drafts"'),
    ([rb'(\HasNoChildren \Drafts) "/" "Personal Drafts"'], 'Personal Drafts', '"Personal Drafts"'),
    ([(rb'(\DRAFTS) "/" {13}', b'Brouillons &-'), b''], 'Brouillons &', '"Brouillons &-"'),
])
def test_save_draft_appends_reply(bridge, folders, folder_name, mailbox):
    connector, imap = bridge
    imap.folders.extend(folders)
    result = asyncio.run(connector().save_draft('sender@example.net', 'Re: Hello', 'A reply',
                                                in_reply_to='INBOX:41:52'))
    folder, flags, message = imap.appended
    assert (folder, flags) == (mailbox, r'(\Draft)')
    assert message['From'] == 'hausvogt@example.net'
    assert message['To'] == 'sender@example.net'
    assert message['Subject'] == 'Re: Hello'
    assert message['Date'].datetime == datetime(2026, 12, 9, 12, tzinfo=timezone.utc)
    assert re.fullmatch(r'<[^<>\s@]+@[^<>\s@]+>', message['Message-ID'])
    assert message['Message-ID'] != '<parent@example.net>'
    assert message['In-Reply-To'] == '<parent@example.net>'
    assert message['References'] == '<root@example.net> <parent@example.net>'
    assert message.get_content().strip() == 'A reply'
    assert f'{folder_name} in Proton Mail' in result
    assert 'The draft was not sent.' in result
    assert 'The owner must open it there and press Send.' in result


@pytest.mark.parametrize(('headers', 'parent', 'references'), [
    (b'Message-ID: <caf\xc3\xa9@example.net>', None, None),
    (b'Message-ID: <note\x00@example.net>', None, None),
    (b'Message-ID: <parent@example.net>\r\n'
     b'References: <root@example.net> <caf\xc3\xa9@example.net> <note\x7f@example.net>',
     '<parent@example.net>', '<root@example.net> <parent@example.net>'),
    (b'Message-ID: <parent@example.net>\r\nIn-Reply-To: <caf\xc3\xa9@example.net> <note\x00@example.net>',
     '<parent@example.net>', '<parent@example.net>'),
])
def test_save_draft_omits_unusable_thread_ids(bridge, monkeypatch, headers, parent, references):
    connector, imap = bridge
    monkeypatch.setattr(email, 'make_msgid', lambda: '<draft@example.net>')
    imap.raw_messages[52] = headers + b'\r\n\r\nSample body'

    result = asyncio.run(connector().save_draft('sender@example.net', 'Re: Sample', 'A reply',
                                                in_reply_to='INBOX:41:52'))

    assert result.startswith('Saved in Drafts')
    _, _, message = imap.appended
    assert message['In-Reply-To'] == parent
    assert message['References'] == references


def test_email_tools_are_draft_only(bridge):
    connector, _ = bridge
    tools = {tool.name: tool for tool in connector().tools()}
    assert 'send_email' not in tools
    assert {name for name, tool in tools.items() if tool.side_effect} == {'mark_read', 'move_email'}
    owner_instructions = 'The draft is not sent. The owner must open it in Proton Mail and press Send.'
    draft_description = tools['save_draft'].description
    assert owner_instructions in draft_description
    for name, tool in tools.items():
        description = tool.description
        if name == 'save_draft':
            description = description.replace(owner_instructions, '', 1)
        assert not re.search(r'\b(?:send|sends|sending|sent|deliver|delivers|delivering|dispatch)\b',
                             description, re.IGNORECASE), name


def test_only_the_owner_invite_mailer_imports_smtplib():
    package = Path(__file__).resolve().parents[1] / 'hausvogt'
    result = subprocess.run(['grep', '-rIlw', '--include=*.py', 'smtplib', str(package)],
                            capture_output=True, text=True)
    assert result.stdout.split() == [str(package / 'connectors' / 'invites.py')]


@pytest.mark.parametrize(('host', 'verify'), [
    ('localhost', False), ('127.0.0.1', False), ('127.0.0.2', True),
    ('::1', True), ('localhost.example.net', True),
])
def test_tls_certificate_verification_scope(host, verify):
    context = email._tls_context(host)
    assert context.check_hostname == verify
    assert context.verify_mode == (ssl.CERT_REQUIRED if verify else ssl.CERT_NONE)


def test_restart_between_fetch_and_triage_loses_nothing_and_triages_once(bridge, tmp_path):
    connector, imap = bridge
    imap.messages = {7: imap.messages[7], 8: imap.messages[8]}
    settings = Settings(data_dir=tmp_path)
    memory = Memory(settings.data_dir, settings.tz)
    triaged = []

    async def run():
        mail1 = connector()
        items, commit = await mail1.poll_batch()
        assert [item.meta['uid'] for item in items] == [7, 8]
        # Watermark is not saved until the scheduler commits after durable recording.
        assert not mail1._watermark.exists()

        # Restart before commit: new connector re-fetches and Scheduler stages + commits.
        mail2 = connector()
        agent2 = Agent(settings, None, memory, [mail2])
        calls = 0

        async def triage_crash_on_second(item):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise asyncio.CancelledError()
            triaged.append(item.id)
            return Triage('fyi', f'Summary {item.meta["uid"]}', '')

        agent2.triage = triage_crash_on_second
        scheduler2 = Scheduler(settings, agent2, [mail2])
        with pytest.raises(asyncio.CancelledError):
            await scheduler2._poll_connector(mail2)
        assert mail2._watermark.exists()
        assert triaged == ['INBOX:41:7']

        # Restart after commit/mid-triage: pending item 8 is triaged once; 7 is not re-triaged.
        mail3 = connector()
        agent3 = Agent(settings, None, memory, [mail3])

        async def triage_ok(item):
            triaged.append(item.id)
            return Triage('needs_reply', f'Summary {item.meta["uid"]}', '')

        agent3.triage = triage_ok
        scheduler3 = Scheduler(settings, agent3, [mail3])
        await scheduler3.poll_once()
        assert triaged == ['INBOX:41:7', 'INBOX:41:8']
        assert memory.pending_items('email') == []
        assert memory.triage_row('email', 'INBOX:41:7')['category'] == 'fyi'
        assert memory.triage_row('email', 'INBOX:41:8')['category'] == 'needs_reply'

    try:
        asyncio.run(run())
    finally:
        memory.close()


def test_save_draft_with_empty_reply_reference_saves_a_new_draft(bridge):
    connector, imap = bridge
    result = asyncio.run(connector().save_draft('sender@example.net', 'Hello', 'Body', in_reply_to=''))
    _, flags, message = imap.appended
    assert flags == r'(\Draft)' and message['In-Reply-To'] is None
    assert 'The draft was not sent.' in result


@pytest.mark.parametrize('ref', ['0', 'INBOX:0', 'INBOX:1:99999999999'])
def test_model_read_of_an_impossible_uid_reports_a_changed_email(bridge, ref):
    connector, _ = bridge
    assert asyncio.run(connector().read_email(ref)) == email.EMAIL_CHANGED


def test_approved_move_reply_omits_internal_uid(bridge, tmp_path):
    connector, _ = bridge
    mail = connector()
    settings = Settings(data_dir=tmp_path)
    memory = Memory(settings.data_dir, settings.tz)
    try:
        agent = Agent(settings, None, memory, [mail])
        action_id = memory.stage('move_email', {'ref': 'INBOX:41:17', 'folder': 'Trash'})
        reply = asyncio.run(agent.resolve_action('approve', action_id))
        assert reply == 'Moved to Trash.'
        assert 'UID' not in reply and '17' not in reply
    finally:
        memory.close()


def test_move_email_normalizes_folders_and_rejects_unknown_at_staging(bridge, tmp_path):
    import httpx
    from hausvogt.llm import Ollama
    from test_core import model_reply

    connector, imap = bridge
    imap.folders.extend([
        rb'(\HasNoChildren \Trash) "/" Trash',
        rb'(\HasNoChildren) "/" Archive',
        rb'(\Noselect) "/" Folders',
        rb'(\HasNoChildren) "/" "Folders/Hausvogt Low"',
    ])
    mail = connector()
    settings = Settings(data_dir=tmp_path)
    memory = Memory(settings.data_dir, settings.tz)
    tool_outputs = []

    def make_client(script):
        calls = iter(script)

        def api(request):
            payload = json.loads(request.content)
            if payload['messages'][-1]['role'] == 'tool':
                tool_outputs.append(payload['messages'][-1]['content'])
            return next(calls)

        return httpx.AsyncClient(transport=httpx.MockTransport(api))

    async def run():
        async with make_client([
            model_reply(tool='move_email', arguments={'ref': 'INBOX:41:7', 'folder': 'Bin'}),
            model_reply('Staged moving to Trash.'),
        ]) as client:
            agent = Agent(settings, Ollama(client, settings.ollama_url, settings.model), memory, [mail])
            reply_bin = await agent.chat('Move it to the bin')
        async with make_client([
            model_reply(tool='move_email', arguments={'ref': 'INBOX:41:8', 'folder': 'archive'}),
            model_reply('Staged moving to Archive.'),
        ]) as client:
            agent = Agent(settings, Ollama(client, settings.ollama_url, settings.model), memory, [mail])
            reply_archive = await agent.chat('Move it to archive')
        async with make_client([
            model_reply(tool='move_email', arguments={'ref': 'INBOX:41:9', 'folder': 'TRASH'}),
            model_reply('Staged moving to Trash.'),
        ]) as client:
            agent = Agent(settings, Ollama(client, settings.ollama_url, settings.model), memory, [mail])
            reply_upper = await agent.chat('Move it to TRASH')
        async with make_client([
            model_reply(tool='move_email', arguments={'ref': 'INBOX:41:10', 'folder': 'Taxes'}),
            model_reply('There is no Taxes folder.'),
        ]) as client:
            agent = Agent(settings, Ollama(client, settings.ollama_url, settings.model), memory, [mail])
            reply_unknown = await agent.chat('Move it to Taxes')
        return reply_bin, reply_archive, reply_upper, reply_unknown, agent

    try:
        reply_bin, reply_archive, reply_upper, reply_unknown, agent = asyncio.run(run())
        assert reply_bin.actions[0].arguments == {'ref': 'INBOX:41:7', 'folder': 'Trash'}
        assert 'Folder: Trash' in reply_bin.actions[0].preview()
        assert reply_archive.actions[0].arguments == {'ref': 'INBOX:41:8', 'folder': 'Archive'}
        assert 'Folder: Archive' in reply_archive.actions[0].preview()
        assert reply_upper.actions[0].arguments == {'ref': 'INBOX:41:9', 'folder': 'Trash'}
        assert reply_unknown.actions == []
        assert "Folder 'Taxes' does not exist." in tool_outputs[-1]
        assert 'Trash' in tool_outputs[-1] and 'Archive' in tool_outputs[-1]
        assert 'Folders/Hausvogt Low' in tool_outputs[-1]
        assert 'Folders,' not in tool_outputs[-1]  # \Noselect parent is excluded.
        assert asyncio.run(agent.resolve_action('approve', reply_bin.actions[0].id)) == 'Moved to Trash.'
        assert ('MOVE', '7', '"Trash"') in imap.commands
    finally:
        memory.close()


def test_approved_move_and_inbox_refresh_drop_moved_mail(bridge, tmp_path):
    from types import SimpleNamespace
    from hausvogt.transport import dispatch, resolve_approval

    connector, imap = bridge
    imap.messages = {uid: imap.messages[uid] for uid in (7, 8, 9)}
    mail = connector()
    settings = Settings(data_dir=tmp_path)
    memory = Memory(settings.data_dir, settings.tz)
    llm = SimpleNamespace(complete=lambda *args, **kwargs: asyncio.sleep(0, result="Summary"))
    agent = Agent(settings, llm, memory, [mail])
    scheduler = Scheduler(settings, agent, [mail])
    now = datetime(2026, 12, 9, 12, tzinfo=settings.tz)
    scheduler.now = lambda: now

    async def run():
        items = await mail.poll()
        for item, summary in zip(items, ('Moved via approval', 'Deleted outside Hausvogt', 'Still in inbox')):
            memory.record_triage('email', item, Triage('needs_reply', summary, ''),
                                 now.timestamp(), None, False, item.meta['from'])

        sent = []

        async def send(text, keyboard=None):
            sent.append(text)

        async def no_approval(action):
            raise AssertionError('unexpected approval')

        # Approved move_email marks the triage row handled so /inbox and briefs drop it.
        action_id = memory.stage('move_email', {'ref': 'INBOX:41:7', 'folder': 'Trash'})
        assert await resolve_approval(agent, 'approve', action_id) == 'Moved to Trash.'
        del imap.messages[7]
        assert 'Moved via approval' not in await scheduler.brief('evening', now)

        # Removing an email from INBOX on the server is also pruned on inbox poll refresh.
        del imap.messages[8]
        await scheduler.poll_once()
        await dispatch('/inbox', '', agent, scheduler, send, no_approval)
        await scheduler.drain_mark_read()
        assert 'Moved via approval' not in sent[-1]
        assert 'Deleted outside Hausvogt' not in sent[-1]
        assert '1. 🟡 Needs reply: Still in inbox' in sent[-1]

    try:
        asyncio.run(run())
    finally:
        memory.close()


def test_generic_profile_puts_low_folder_at_root_and_omits_proton(bridge, tmp_path, monkeypatch):
    for key in ('MAIL_PROVIDER', 'LOW_FOLDER', 'IMAP_HOST', 'IMAP_PORT'):
        monkeypatch.delenv(key, raising=False)
    env = tmp_path / '.env'
    env.write_text(
        f'DATA_DIR={tmp_path}\n'
        'IMAP_HOST=imap.example.test\n'
        'IMAP_PORT=993\n'
        'IMAP_USER=owner@example.test\n'
        'IMAP_PASSWORD=secret\n'
        'MAIL_PROVIDER=generic\n'
    )
    loaded = Settings.load(env)
    assert loaded.low_folder == 'Hausvogt Low'
    assert loaded.low_folder_name == 'Hausvogt Low'

    _, imap = bridge
    imap.folders = [b'(\\HasNoChildren) "/" "INBOX"', b'(\\HasNoChildren \\Drafts) "/" "Drafts"']
    generic = email.EmailConnector('127.0.0.1', 1143, 'owner@example.test', 'secret',
                                   data_dir=tmp_path, low_folder=None, provider='generic')
    assert generic.low_folder == 'Hausvogt Low'
    draft_tool = next(tool for tool in generic.tools() if tool.name == 'save_draft')
    assert 'Proton' not in draft_tool.description
    assert 'your mail app' in draft_tool.description

    result = asyncio.run(generic.save_draft('alice@example.test', 'Hello', 'Body text'))
    assert 'Proton' not in result
    assert 'your mail app' in result


def test_non_loopback_generic_host_uses_verifying_ssl_context(monkeypatch, tmp_path):
    import imaplib
    import ssl

    context = email._tls_context('imap.example.test')
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True

    seen_ssl_contexts = []

    class FakeIMAPSSL:
        def __init__(self, host, port, *, ssl_context=None, timeout=None):
            seen_ssl_contexts.append((host, port, ssl_context))

        def login(self, user, password):
            return 'OK', [b'logged in']

        def select(self, folder, readonly=True):
            return 'OK', [b'3']

        def logout(self):
            return 'BYE', [b'ok']

    monkeypatch.setattr(imaplib, 'IMAP4_SSL', FakeIMAPSSL)
    conn = email.EmailConnector('imap.example.test', 993, 'owner@example.test', 'pw', data_dir=tmp_path)
    assert conn.profile.name == 'generic'
    assert asyncio.run(conn.health()) == 'ok 3 messages in INBOX'
    assert len(seen_ssl_contexts) == 1
    host, port, ssl_ctx = seen_ssl_contexts[0]
    assert (host, port) == ('imap.example.test', 993)
    assert ssl_ctx.verify_mode == ssl.CERT_REQUIRED
    assert ssl_ctx.check_hostname is True
