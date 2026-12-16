"""Proton Mail Bridge connector."""

from __future__ import annotations

import logging
import asyncio
import base64
import hashlib
import imaplib
import json
import re
import shlex
import ssl
from collections.abc import Callable
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from difflib import SequenceMatcher
from email import policy
from email.message import EmailMessage, Message
from email.parser import BytesParser
from email.utils import format_datetime, make_msgid, parseaddr, parsedate_to_datetime
from pathlib import Path
from urllib.parse import urlsplit

import css_inline
from bs4 import BeautifulSoup, Comment, NavigableString
from tinycss2 import parse_declaration_list
from tinycss2.color4 import parse_color

from ..llm import is_invisible
from .base import Connector, Item, Tool, tool_schema, write_private_atomic


_UTC = timezone.utc
_MONTHS = 'Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec'.split()
log = logging.getLogger(__name__)
_INTERNAL_DATE = re.compile(rb'\bINTERNALDATE "([^"]+)"', re.I)
_FETCH_UID = re.compile(rb'\bUID (\d+)\b', re.I)
_FETCH_FLAGS = re.compile(rb'\bFLAGS \(([^)]*)\)', re.I)
@dataclass(frozen=True)
class MailProviderProfile:
    """Provider-specific IMAP conventions and user-facing wording."""
    name: str
    folder_prefix: str
    default_low_folder: str
    drafts_folder: str
    provider_name: str


PROTON_PROFILE = MailProviderProfile(
    name='proton',
    # Proton Bridge shows the owner's folders under Folders/; CREATE there makes a Proton folder.
    folder_prefix='Folders/',
    default_low_folder='Folders/Hausvogt Low',
    drafts_folder='Drafts',
    provider_name='Proton Mail',
)
GENERIC_PROFILE = MailProviderProfile(
    name='generic',
    folder_prefix='',
    default_low_folder='Hausvogt Low',
    drafts_folder='Drafts',
    provider_name='your mail app',
)
MAIL_PROFILES: dict[str, MailProviderProfile] = {
    'proton': PROTON_PROFILE,
    'generic': GENERIC_PROFILE,
}
_LOOPBACK_HOSTS = {'127.0.0.1', 'localhost'}
LOW_FOLDER = PROTON_PROFILE.default_low_folder


def resolve_mail_profile(provider: str = '', host: str = '127.0.0.1', port: int = 1143) -> MailProviderProfile:
    """Select the mail provider profile from MAIL_PROVIDER or IMAP host/port defaults."""
    key = provider.strip().lower()
    if key:
        if key not in MAIL_PROFILES:
            raise ValueError(f'Unknown MAIL_PROVIDER {provider!r}; expected proton or generic')
        return MAIL_PROFILES[key]
    if host.strip().lower() in _LOOPBACK_HOSTS and int(port) == 1143:
        return PROTON_PROFILE
    return GENERIC_PROFILE
RESULTS_BUDGET = 2000  # bytes; the agent clips tool results at 2400
FUZZY_CANDIDATES_PER_TERM = 200
_SEARCH_FILLER_WORDS = {
    'a', 'about', 'an', 'and', 'can', 'could', 'email', 'emails', 'event', 'find', 'for', 'from',
    'in', 'mail', 'me', 'message', 'messages', 'my', 'of', 'on', 'please', 'read', 'show',
    'that', 'the', 'this', 'to', 'you',
}
_LIST_HEADERS = '(UID BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)])'
EMAIL_CHANGED = 'This email changed on the server; run /inbox again'
_MESSAGE_ID = re.compile(r'<[^<>\s]+>')
_LIST_ENTRY = re.compile(rb'\(([^)]*)\) (?:NIL|"(?:\\.|[^"\\])*") (.+)')
_BLOCK_TAGS = {'address', 'article', 'br', 'div', 'h1', 'h2', 'h3', 'h4',
               'h5', 'h6', 'hr', 'li', 'p', 'pre', 'section', 'table', 'tr'}
_EMBEDDED_TAGS = {'svg', 'foreignobject', 'template', 'noscript', 'object', 'iframe'}
_HIDDEN_TAGS = {'blockquote', 'head', 'script', 'style'} | _EMBEDDED_TAGS
_QUOTE_CLASSES = {'gmail_quote', 'gmail_signature', 'protonmail_quote',
                  'protonmail_signature', 'moz-cite-prefix', 'moz-signature',
                  'yahoo_quoted', 'outlookmessageheader', 'divrplyfwdmsg'}
_REPLY_HEADERS = {'divrplyfwdmsg', 'outlookmessageheader'}
_DEFAULT_COLORS = (parse_color('black'), (1.0, 1.0, 1.0))


def _inline_style(style):
    declarations = {}
    for rule in parse_declaration_list(style, skip_comments=True, skip_whitespace=True):
        if rule.type != 'declaration':
            continue
        # The background shorthand also resets background-color.
        name = 'background-color' if rule.lower_name == 'background' else rule.lower_name
        previous = declarations.get(name)
        if previous is None or rule.important or not previous.important:
            declarations[name] = rule
    return {
        name: [token for token in rule.value if token.type not in {'whitespace', 'comment'}]
        for name, rule in declarations.items()
    }


_PX_UNITS = {'px': 1.0, 'pt': 96.0 / 72.0, 'em': 16.0, 'rem': 16.0}


def _to_px(value: float, unit: str) -> float | None:
    if value == float('inf'):
        return None
    if not unit:
        return 0.0 if value == 0 else None
    scale = _PX_UNITS.get(unit)
    return value * scale if scale is not None else None


def _hides_element(tag, style):
    def keyword(name):
        return [token.lower_value for token in style.get(name, ()) if token.type == 'ident']

    def numeric_value(token):
        if token.type in {'number', 'dimension'}:
            return token.value, getattr(token, 'lower_unit', '')
        if token.type == 'percentage':
            return token.value, '%'
        return float('inf'), ''

    def number(name, *, extra_keywords=()):
        tokens = style.get(name, ())
        values = [token for token in tokens
                  if token.type != 'ident' or token.lower_value not in extra_keywords]
        return numeric_value(values[0]) if len(values) == 1 else (float('inf'), '')

    def function_args(token, name):
        if token.type != 'function' or token.lower_name != name:
            return []
        return [arg for arg in token.arguments
                if arg.type not in {'whitespace', 'comment'} and arg != ',']

    def clips_to_zero(name, function):
        tokens = style.get(name, ())
        if len(tokens) != 1:
            return False
        args = function_args(tokens[0], function)
        if function == 'rect':
            return len(args) == 4 and all(numeric_value(arg)[0] == 0 for arg in args)
        if function == 'circle':
            return bool(args) and numeric_value(args[0])[0] == 0
        if not 1 <= len(args) <= 4 or any(arg.type != 'percentage' for arg in args):
            return False
        top = args[0]
        right = args[1] if len(args) >= 2 else top
        bottom = args[2] if len(args) >= 3 else top
        left = args[3] if len(args) == 4 else right
        return top.value + bottom.value >= 100 or left.value + right.value >= 100

    opacity_val, opacity_unit = number('opacity')
    opacity = opacity_val / 100.0 if opacity_unit == '%' else opacity_val
    font_size, font_unit = number('font-size')
    font_size_px = _to_px(font_size, font_unit)
    font = style.get('font', ())
    transforms = style.get('transform', ())
    positioned = keyword('position') in (['absolute'], ['fixed'])
    return (
        tag.has_attr('hidden') or tag.get('aria-hidden', '').strip().lower() == 'true'
        or keyword('display') == ['none'] or keyword('visibility') == ['hidden']
        or opacity < 0.1
        # Zero/tiny font size also covers zero-font, zero-line-height preheaders.
        or font_size == 0 or (font_size_px is not None and font_size_px < 4)
        or (not style.get('font-size') and font and numeric_value(font[0])[0] == 0)
        or any(any(value in {'hidden', 'clip'} for value in keyword(overflow))
               and any(number(name)[0] == 0 for name in dimensions)
               for overflow, dimensions in (
                   ('overflow', ('height', 'max-height', 'width', 'max-width')),
                   ('overflow-x', ('width', 'max-width')),
                   ('overflow-y', ('height', 'max-height')),
               ))
        or clips_to_zero('clip', 'rect') or clips_to_zero('clip-path', 'inset')
        or clips_to_zero('clip-path', 'circle')
        or any(abs(numeric_value(arg)[0]) <= (1 if arg.type == 'percentage' else 0.01)
               for token in transforms for fn in ('scale', 'scalex', 'scaley')
               for arg in function_args(token, fn))
        or (positioned and (
            min(number('left')[0], number('top')[0]) < 0
            or any((px := _to_px(*number(prop))) is not None and abs(px) > 1000
                   for prop in ('left', 'right', 'top'))
            or any((px := _to_px(*numeric_value(arg))) is not None and abs(px) > 1000
                   for token in transforms for fn in ('translate', 'translatex', 'translatey')
                   for arg in function_args(token, fn))
        ))
        or any((px := _to_px(*numeric_value(token))) is not None and px < -1000
               for prop in ('margin', 'margin-left', 'margin-right', 'margin-top', 'margin-bottom')
               for token in style.get(prop, ()))
        or number('text-indent', extra_keywords=('hanging', 'each-line'))[0] < -999
    )


def _css_color(tokens):
    for token in reversed(tokens):
        color = parse_color(token)
        if color is not None and color != 'currentcolor':
            try:
                return color.to('srgb')
            except NotImplementedError:
                continue
    return None


def _over(color, background):
    return tuple(
        behind if channel is None else behind + (channel - behind) * color.alpha
        for channel, behind in zip(color.coordinates, background)
    )


def _link_host(href):
    # Browsers treat backslashes as separators in HTTP(S) URLs.
    try:
        url = urlsplit(href.replace('\\', '/'))
        if url.scheme in {'http', 'https'} or (not url.scheme and url.netloc):
            return url.hostname
    except ValueError:
        pass
    return None


def _remove_reply(tag, soup):
    node = tag
    while node is not soup:
        for sibling in list(node.next_siblings):
            sibling.decompose()
        node = node.parent
    tag.decompose()


def _html_to_text(html: str) -> str:
    source = BeautifulSoup(html, 'html.parser')
    # Drop embedded subtrees before the HTML5 inliner can move their contents.
    for tag in source.find_all(_EMBEDDED_TAGS):
        if not tag.decomposed:
            tag.decompose()
    # The HTML5 inliner moves stray head text into the body. Retain only its CSS.
    for head in source.find_all('head'):
        if not head.decomposed:
            for style in head.find_all('style'):
                head.insert_before(style.extract())
            head.decompose()
    for tag in source.find_all(attrs={'data-css-inline': True}):
        del tag['data-css-inline']
    try:
        inlined = css_inline.inline(str(source), load_remote_stylesheets=False)
    except css_inline.InlineError:
        return ''

    soup = BeautifulSoup(inlined, 'html.parser')
    for comment in soup.find_all(string=lambda text: isinstance(text, Comment)):
        comment.extract()
    colors = {}
    for tag in soup.find_all(True):
        if tag.decomposed:
            continue
        classes = {name.lower() for name in tag.get('class', ())}
        classes.add(tag.get('id', '').lower())
        style = _inline_style(tag.get('style', ''))
        if tag.name in _HIDDEN_TAGS or _hides_element(tag, style):
            tag.decompose()
            continue
        if classes & _REPLY_HEADERS:
            _remove_reply(tag, soup)
            break
        if classes & _QUOTE_CLASSES:
            tag.decompose()
            continue

        foreground, background = colors.get(id(tag.parent), _DEFAULT_COLORS)
        foreground = _css_color(style.get('color', ())) or foreground
        paint = _css_color(style.get('background-color', ()))
        if paint is not None:
            background = _over(paint, background)
        colors[id(tag)] = foreground, background
        visible_color = _over(foreground, background)
        if max(abs(front - back) for front, back in zip(visible_color, background)) <= 16 / 255:
            for string in tag.find_all(string=True, recursive=False):
                string.extract()

    for link in soup.find_all('a', href=True):
        if link.get_text(strip=True) and (host := _link_host(link['href'])):
            link.append(f' [{host}]')
    for string in list(soup.strings):
        if type(string) is NavigableString:
            string.replace_with(re.sub(r'\s+', ' ', string))
    for tag in soup.find_all(_BLOCK_TAGS):
        tag.insert_before('\n')
        if tag.name not in {'br', 'hr'}:
            tag.insert_after('\n')
    return soup.get_text()


def trim_reply(text: str) -> str:
    """Remove conventional reply, forwarded-message and signature lines."""
    lines = text.splitlines()
    kept = []
    for index, line in enumerate(lines):
        stripped = line.strip()
        if (stripped in {'--', '__', '-----Original Message-----', 'Begin forwarded message:'}
                or re.fullmatch(r'-+\s*Forwarded message\s*-+', stripped, re.I)
                or re.fullmatch(r'Sent from my (?:iPhone|iPad|Android.*)', stripped, re.I)):
            break
        if stripped.lower().startswith('on '):
            attribution = ' '.join(piece.strip() for piece in lines[index:index + 3])
            if re.match(r'On .+?\bwrote:', attribution, re.I):
                break
        if re.match(r'From:\s+\S', stripped, re.I) and any(
            re.match(r'(Sent|Date|To|Subject):\s+\S', following.strip(), re.I)
            for following in lines[index + 1:index + 5]
        ):
            break
        if not stripped.startswith('>'):
            kept.append(line.rstrip())
    return re.sub(r'\n{3,}', '\n\n', '\n'.join(kept)).strip()


def _decode_body(part: EmailMessage) -> str:
    payload = part.get_payload(decode=True)
    if not isinstance(payload, bytes):
        return ''
    charset = part.get_content_charset()
    for encoding in (charset, 'utf-8', 'windows-1252'):
        if encoding:
            try:
                return payload.decode(encoding)
            except (LookupError, UnicodeError):
                continue
    return payload.decode('utf-8', errors='replace')


def _header(message: Message, name: str) -> str:
    try:
        return str(message.get(name, ''))
    except (ValueError, IndexError):
        return str(next((value for key, value in message.raw_items() if key.lower() == name.lower()), ''))


def clean_body(body: str, *, html: bool = False) -> str:
    if html:
        body = _html_to_text(body)
    return ''.join(char for char in body if not (is_invisible(char) or 0xE0000 <= ord(char) <= 0xE007F))


def parse_email(raw: bytes, uid: int, folder: str = 'INBOX', uidvalidity: int = 0) -> Item:
    """Decode mail into plain text and metadata without any mailbox operations."""
    message = BytesParser(policy=policy.default).parsebytes(raw)
    part = message.get_body(preferencelist=('plain', 'html'))
    body = _decode_body(part) if part is not None else ''
    body = clean_body(body, html=part is not None and part.get_content_type() == 'text/html')
    sender = _header(message, 'From')
    subject = _header(message, 'Subject')
    ref = f'{folder}:{uidvalidity}:{uid}'
    return Item('email', ref, f'{sender}: {subject}', trim_reply(body)[:4000], {
        'from': sender,
        'subject': subject,
        'to': _header(message, 'To'),
        'date': _header(message, 'Date'),
        'message_id': _header(message, 'Message-ID'),
        'uid': uid,
        'folder': folder,
        'ref': ref,
        'list_unsubscribe': _header(message, 'List-Unsubscribe'),
    })


def _tls_context(host: str) -> ssl.SSLContext:
    context = ssl.create_default_context()
    if host.strip().lower() in _LOOPBACK_HOSTS:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    return context


def _require_ok(response, operation):
    status, data = response
    if status != 'OK':
        raise imaplib.IMAP4.error(f'{operation} failed ({status})')
    return data


def _quote(value: str) -> str:
    if any(char in value for char in '\r\n\x00'):
        raise ValueError('IMAP arguments cannot contain CR, LF or NUL')
    return '"' + value.replace('\\', '\\\\').replace('"', '\\"') + '"'


def _folder_arg(folder: str) -> str:
    # IMAP treats INBOX case-insensitively; models write "Inbox" too.
    if folder.casefold() == 'inbox':
        folder = 'INBOX'

    def encode(match):
        value = base64.b64encode(match[0].encode('utf-16-be')).decode('ascii')
        return '&' + value.rstrip('=').replace('/', ',') + '-'

    return _quote(re.sub(r'[^\x20-\x7e]+', encode, folder.replace('&', '&-')))


def _folder_name(value: bytes) -> str:
    def decode(match):
        encoded = match[1].replace(',', '/')
        if not encoded:
            return '&'
        return base64.b64decode(encoded + '=' * (-len(encoded) % 4)).decode('utf-16-be')

    return re.sub(r'&([A-Za-z0-9+,]*)-', decode, value.decode('utf-8', errors='replace'))


def _listed_folders(entries):
    for entry in entries or []:
        header = entry[0] if isinstance(entry, tuple) else entry
        match = _LIST_ENTRY.fullmatch(header) if isinstance(header, bytes) else None
        if not match:
            continue
        flags, name = match.groups()
        if isinstance(entry, tuple):
            name = entry[1]
        elif name.startswith(b'"') and name.endswith(b'"'):
            name = re.sub(rb'\\(["\\])', rb'\1', name[1:-1])
        yield flags.lower().split(), _folder_name(name)


_FOLDER_ALIASES: tuple[tuple[bytes, tuple[str, ...]], ...] = (
    (rb'\trash', ('trash', 'bin', 'deleted', 'deleted items', 'deleted messages')),
    (rb'\archive', ('archive', 'archived', 'archives')),
    (rb'\junk', ('spam', 'junk', 'junk email', 'junk mail')),
    (rb'\drafts', ('drafts', 'draft')),
    (rb'\sent', ('sent', 'sent items', 'sent mail', 'sent messages')),
)


def normalize_folder_name(
    requested: str,
    listed: list[tuple[list[bytes], str]],
    *,
    folder_prefix: str = 'Folders/',
) -> tuple[str | None, list[str]]:
    """Resolve a requested folder case-insensitively against real selectable IMAP folders and known aliases."""
    selectable = [(flags, name) for flags, name in listed if rb'\noselect' not in flags]
    names = [name for _, name in selectable]
    candidate = requested.strip() if isinstance(requested, str) else ''
    if not candidate:
        return None, names
    if candidate in names:
        return candidate, names
    folded = candidate.casefold()
    for name in names:
        if name.casefold() == folded:
            return name, names
    prefix = folder_prefix.casefold()
    if prefix and '/' not in candidate:
        leaf_matches = [name for name in names if name.casefold() == f'{prefix}{folded}']
        if len(leaf_matches) == 1:
            return leaf_matches[0], names
    for flag, aliases in _FOLDER_ALIASES:
        if folded not in aliases:
            continue
        flagged = next((name for flags, name in selectable if flag in flags), None)
        if flagged is not None:
            return flagged, names
        for alias in aliases:
            targets = (alias, f'{prefix}{alias}') if prefix else (alias,)
            for name in names:
                if name.casefold() in targets:
                    return name, names
    return None, names


def _imap_date(day: date) -> str:
    return f'{day.day}-{_MONTHS[day.month - 1]}-{day.year}'


def _search_terms(query: str) -> tuple[list[str], list[str]]:
    filters = []
    lexer = shlex.shlex(query, posix=True)
    lexer.quotes = '"'
    lexer.whitespace_split = True
    lexer.commenters = ''
    try:
        words = list(lexer)
    except ValueError:
        words = query.split()
    modes = {'FROM', 'SUBJECT', 'TEXT', 'SINCE'}
    bare = []
    while words:
        token = words.pop(0)
        field, separator, value = token.partition(':')
        field = field.upper()
        if not separator or field not in modes:  # Only "from:" with a colon is a filter; "from" is a word.
            if any(char.isspace() for char in token):
                filters.extend(('TEXT', _quote(token)))  # Preserve a quoted phrase.
            elif token:
                bare.append(token)
            continue
        if not value:
            if not words:
                raise ValueError(f'{field} requires a value')
            value = words.pop(0)
        if field == 'SINCE':
            try:
                value = _imap_date(date.fromisoformat(value))
            except ValueError:
                if not re.fullmatch(r'\d{1,2}-(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)-\d{4}', value, re.I):
                    raise ValueError('SINCE requires a date such as 2026-12-09') from None
        else:
            value = _quote(value)
        filters.extend((field, value))
    return filters, bare


def _fuzzy_score(entry, words):
    tokens = set(re.findall(r'\w+', f'{entry["from"]} {entry["subject"]}'.casefold()))
    return sum(
        1.0 if word in tokens else
        max((SequenceMatcher(None, word, token).ratio() for token in tokens), default=0)
        for word in words
    )


def _header_search_term(word: str) -> str:
    value = _quote(word)
    return f'OR FROM {value} SUBJECT {value}'


def compact_mail_results(entries, limit: int, total: int) -> str:
    items, size = [], 2  # The surrounding brackets.
    for entry in entries:
        entry_size = len(json.dumps(entry, ensure_ascii=False).encode()) + (2 if items else 0)
        if size + entry_size > RESULTS_BUDGET:
            items.append({'note': f'{total - len(items)} more matches not shown; narrow the search'})
            break
        items.append(entry)
        size += entry_size
        if len(items) == limit:
            break
    return json.dumps(items, ensure_ascii=False)


def _uid_arg(uid: int) -> str:
    value = str(uid)
    if not re.fullmatch(r'[1-9][0-9]*', value) or int(value) > 0xFFFFFFFF:
        raise ValueError('Expected a single positive IMAP UID')
    return value


def _response_number(imap, name: str) -> int:
    _, data = imap.response(name)
    return int(data[-1]) if data and data[-1] is not None else 0


class _EmailChanged(ValueError):
    def __init__(self):
        super().__init__(EMAIL_CHANGED)


def _select_ref(imap, ref: str, *, readonly: bool):
    try:
        folder, validity, uid = ref.rsplit(':', 2)
        validity = int(_uid_arg(validity))
        uid = int(_uid_arg(uid))
        folder_arg = _folder_arg(folder)
    except (AttributeError, ValueError):
        raise _EmailChanged() from None
    if not folder or imap.select(folder_arg, readonly=readonly)[0] != 'OK':
        raise _EmailChanged()
    if _response_number(imap, 'UIDVALIDITY') != validity:
        raise _EmailChanged()
    return folder, validity, uid


def _fetch_literals(imap, uid_set: str, spec: str):
    data = _require_ok(imap.uid('FETCH', uid_set, spec), 'UID FETCH') or []
    for index, entry in enumerate(data):
        if isinstance(entry, tuple) and isinstance(entry[1], bytes):
            header, raw = entry
            if index + 1 < len(data):
                trailer = data[index + 1]
                if isinstance(trailer, bytes) and trailer.startswith(b' '):
                    header += trailer
            yield header, raw


def _fetch(imap, uid: int, spec: str = '(UID FLAGS INTERNALDATE BODY.PEEK[])'):
    for header, raw in _fetch_literals(imap, _uid_arg(uid), spec):
        matched_uid = _FETCH_UID.search(header)
        if matched_uid is None or int(matched_uid[1]) == int(uid):
            return header, raw
    return None


def _message_time(header: bytes, raw: bytes) -> datetime | None:
    internal = _INTERNAL_DATE.search(header)
    try:
        if internal:
            value = internal[1].decode('ascii').replace('-', ' ', 2)
        else:
            value = BytesParser(policy=policy.default).parsebytes(raw, headersonly=True).get('Date')
        instant = parsedate_to_datetime(str(value))
        return instant.replace(tzinfo=_UTC) if instant.tzinfo is None else instant
    except (ValueError, TypeError):
        return None


class EmailConnector(Connector):
    name = 'email'
    is_mail = True

    @classmethod
    def skip_reason(cls, settings) -> str | None:
        return None if settings.email_configured else 'skipped (IMAP credentials unset)'

    @classmethod
    def from_settings(cls, settings) -> 'EmailConnector':
        return cls(
            settings.imap_host,
            settings.imap_port,
            settings.imap_user,
            settings.imap_password,
            state_dir=settings.data_dir,
            low_folder=settings.low_folder,
            provider=getattr(settings, 'mail_provider', ''),
        )

    def __init__(
        self,
        host,
        port,
        user,
        password,
        state_dir=None,
        *,
        data_dir=None,
        low_folder: str | None = None,
        provider: str = '',
    ):
        self.host = host
        self.port = port
        self.user = user
        self.password = password
        self.profile = resolve_mail_profile(provider, host, port)
        self.low_folder = low_folder if low_folder is not None else self.profile.default_low_folder
        account = hashlib.sha256(f'{host}:{port}:{user}'.encode()).hexdigest()
        self._watermark = Path(state_dir if state_dir is not None else data_dir) / f'email-{account}.json'
        self._poll_lock = asyncio.Lock()

    @contextmanager
    def _imap(self):
        context = _tls_context(self.host)
        if int(self.port) == 993:
            imap = imaplib.IMAP4_SSL(self.host, self.port, ssl_context=context, timeout=15)
        else:
            imap = imaplib.IMAP4(self.host, self.port, timeout=15)
        try:
            if int(self.port) != 993:
                imap.starttls(context)
            imap.login(self.user, self.password)
            yield imap
        finally:
            with suppress(imaplib.IMAP4.error, OSError):
                imap.logout()

    @staticmethod
    def _search(imap, *terms) -> list[int]:
        criteria = ' '.join(terms)
        charset = () if criteria.isascii() else ('CHARSET', 'UTF-8')
        data = _require_ok(imap.uid('SEARCH', *charset, criteria.encode('utf-8')), 'UID SEARCH')
        return sorted({int(uid) for line in data if isinstance(line, bytes) for uid in line.split()})

    def _save_watermark(self, validity: int, uid: int, since: float):
        payload = json.dumps({'uidvalidity': validity, 'uid': uid, 'since': since}).encode('utf-8')
        write_private_atomic(self._watermark, payload)

    def _poll_uncommitted(self) -> tuple[list[Item], Callable[[], None]]:
        try:
            state = json.loads(self._watermark.read_text())
        except FileNotFoundError:
            state = None
        with self._imap() as imap:
            _require_ok(imap.select('INBOX', readonly=True), 'SELECT INBOX')
            validity = _response_number(imap, 'UIDVALIDITY')
            first = state is None or state['uidvalidity'] != validity
            now = datetime.now(_UTC)
            cutoff = now - timedelta(hours=24)
            watermark = 0 if first else state['uid']
            # Triage only unread mail that arrived after Hausvogt started watching this mailbox.
            # Bridge's first sync and folder moves add old mail with new UIDs.
            since = cutoff.timestamp() if first else state.get('since', cutoff.timestamp())
            if first:
                snapshot = max(0, _response_number(imap, 'UIDNEXT') - 1)
                if not snapshot:
                    snapshot = max(self._search(imap, 'ALL'), default=0)
                # IMAP SINCE compares the server's calendar date, ignoring time and offset.
                uids = self._search(imap, 'SINCE', _imap_date(cutoff.date() - timedelta(days=1)))
                watermark = max(snapshot, max(uids, default=0))
                candidates = reversed(uids)
            else:
                if watermark == 0xFFFFFFFF:
                    return [], lambda: None
                uids = [uid for uid in self._search(imap, 'UID', f'{watermark + 1}:*') if uid > watermark]
                candidates = iter(uids)
            items = []
            for uid in candidates:
                fetched = _fetch(imap, uid)
                if fetched is not None:
                    header, raw = fetched
                    instant = _message_time(header, raw)
                    flags = _FETCH_FLAGS.search(header)
                    seen = flags is not None and rb'\seen' in flags[1].lower().split()
                    if not seen and (instant is not None and since <= instant.timestamp() <= now.timestamp()
                                     if first else instant is None or instant.timestamp() >= since):
                        items.append(parse_email(raw, uid, uidvalidity=validity))
                if first and len(items) == 50:
                    break
            updated = max(watermark, max(uids, default=0))
            needs_save = first or updated != state['uid'] or 'since' not in state

            def commit():
                if needs_save:
                    self._save_watermark(validity, updated, since)

            return (list(reversed(items)) if first else items), commit

    async def poll_batch(self) -> tuple[list[Item], Callable[[], None]]:
        async with self._poll_lock:
            # Keep the lock until the worker finishes fetching.
            worker = asyncio.create_task(asyncio.to_thread(self._poll_uncommitted))
            try:
                return await asyncio.shield(worker)
            except asyncio.CancelledError:
                with suppress(Exception):
                    await worker
                raise

    @staticmethod
    def _header_entries(imap, folder, validity, uids, batch_size=50):
        for offset in range(0, len(uids), batch_size):
            batch = uids[offset:offset + batch_size]
            headers = {}
            for response, raw in _fetch_literals(imap, ','.join(map(_uid_arg, batch)), _LIST_HEADERS):
                if matched := _FETCH_UID.search(response):
                    headers[int(matched[1])] = BytesParser(policy=policy.default).parsebytes(raw, headersonly=True)
            for uid in batch:
                if uid in headers:
                    message = headers[uid]
                    yield {'ref': f'{folder}:{validity}:{uid}', 'from': _header(message, 'From')[:120],
                           'subject': _header(message, 'Subject')[:160], 'date': _header(message, 'Date')[:40]}

    def _results(self, folder, limit, filters, words=()) -> str:
        limit = max(0, int(limit))
        if not limit:
            return '[]'
        words = [word for word in words if word.casefold() not in _SEARCH_FILLER_WORDS] or words
        with self._imap() as imap:
            _require_ok(imap.select(_folder_arg(folder), readonly=True), 'SELECT')
            validity = _response_number(imap, 'UIDVALIDITY')
            if not validity:
                raise imaplib.IMAP4.error('SELECT did not report UIDVALIDITY')
            literal = [*filters, *map(_header_search_term, words)]
            uids = self._search(imap, *(literal or ['ALL']))
            if uids or not words:
                entries = self._header_entries(imap, folder, validity, uids[::-1], min(limit, 50))
                return compact_mail_results(entries, limit, len(uids))

            candidates = set()
            for word in dict.fromkeys(words):
                matches = self._search(imap, *filters, _header_search_term(word))
                candidates.update(matches[-FUZZY_CANDIDATES_PER_TERM:])
            entries = self._header_entries(imap, folder, validity, sorted(candidates, reverse=True))
            folded_words = [word.casefold() for word in words]
            ranked = sorted(entries, key=lambda entry: _fuzzy_score(entry, folded_words), reverse=True)
            return compact_mail_results(ranked, limit, len(ranked))

    async def search_email(self, query: str, folder: str = 'INBOX', limit: int = 10) -> str:
        return await asyncio.to_thread(self._results, folder, limit, *_search_terms(query))

    def _read(self, ref: str, strict: bool = False) -> str:
        with self._imap() as imap:
            # Reading changes nothing, so a model read of a bare UID, FOLDER:UID, or a reference with an
            # outdated or invented UIDVALIDITY reads the folder's current message, which reports its own
            # full reference. Owner buttons read strictly; moves and flags always require UIDVALIDITY.
            loose = None if strict else re.fullmatch(r'(?:(.+?)(?::\d+)?:)?(\d+)', str(ref).strip())
            if loose:
                folder = loose[1] or 'INBOX'
                if folder.casefold() == 'inbox':
                    folder = 'INBOX'
                try:
                    status = imap.select(_folder_arg(folder), readonly=True)[0]
                except ValueError:
                    raise _EmailChanged() from None
                if status != 'OK':
                    raise _EmailChanged()
                validity, uid = _response_number(imap, 'UIDVALIDITY'), int(loose[2])
                if not 0 < uid <= 0xFFFFFFFF:
                    raise _EmailChanged()  # An invented UID names no message.
            else:
                folder, validity, uid = _select_ref(imap, ref, readonly=True)
            fetched = _fetch(imap, uid)
            if fetched is None:
                raise _EmailChanged()
            return json.dumps(asdict(parse_email(fetched[1], uid, folder, validity)), ensure_ascii=False)

    async def read_email(self, ref: str, strict: bool = False) -> str:
        try:
            return await asyncio.to_thread(self._read, ref, strict)
        except _EmailChanged as exc:
            return str(exc)

    def _unsubscribe_header(self, sender: str) -> str:
        """The List-Unsubscribe header of the sender's newest mail in the inbox or Hausvogt Low. Headers only."""
        target = (parseaddr(sender)[1] or sender.strip()).casefold()
        if not target:
            return ''
        with self._imap() as imap:
            for folder in ('INBOX', self.low_folder):
                status, _ = imap.select(_folder_arg(folder), readonly=True)
                if status != 'OK':
                    continue
                for uid in list(reversed(self._search(imap, 'FROM', _quote(sender))))[:10]:
                    fetched = _fetch(imap, uid, '(UID BODY.PEEK[HEADER.FIELDS (FROM LIST-UNSUBSCRIBE)])')
                    if not fetched:
                        continue
                    headers = BytesParser(policy=policy.default).parsebytes(fetched[1], headersonly=True)
                    if parseaddr(_header(headers, 'From'))[1].casefold() != target:
                        continue
                    value = _header(headers, 'List-Unsubscribe')
                    if value:
                        return value
        return ''

    async def unsubscribe_header(self, sender: str) -> str:
        """Not a model tool: /unsubscribe fills in links for mail triaged before links were saved."""
        return await asyncio.to_thread(self._unsubscribe_header, sender)

    async def list_unread(self, limit: int = 10) -> str:
        return await asyncio.to_thread(self._results, 'INBOX', limit, ('UNSEEN',))

    def _list_folders(self) -> str:
        with self._imap() as imap:
            entries = _require_ok(imap.list(), 'LIST')
        return json.dumps([name for _, name in _listed_folders(entries)], ensure_ascii=False)

    async def list_folders(self) -> str:
        return await asyncio.to_thread(self._list_folders)

    def _resolve_folder(self, folder: str) -> tuple[str | None, list[str]]:
        with self._imap() as imap:
            entries = _require_ok(imap.list(), 'LIST')
        return normalize_folder_name(
            folder,
            list(_listed_folders(entries)),
            folder_prefix=self.profile.folder_prefix,
        )

    async def resolve_folder(self, folder: str) -> tuple[str | None, list[str]]:
        return await asyncio.to_thread(self._resolve_folder, folder)

    def _mark_seen(self, ref: str) -> bool:
        with self._imap() as imap:
            _, _, uid = _select_ref(imap, ref, readonly=False)
            # A UID STORE for an absent UID can succeed without changing anything.
            data = _require_ok(imap.uid('STORE', _uid_arg(uid), '+FLAGS', r'(\Seen)'), 'UID STORE') or []
            if not any(isinstance(line, bytes) and (match := _FETCH_UID.search(line)) and int(match[1]) == uid
                       and (flags := _FETCH_FLAGS.search(line)) and rb'\seen' in flags[1].lower().split()
                       for line in data):
                raise _EmailChanged()
        return True

    async def mark_read(self, ref: str) -> str:
        try:
            await self.mark_seen(ref)
        except _EmailChanged as exc:
            return str(exc)
        return 'Marked read.'

    def _mark_seen_batch(self, refs: list[str]) -> list[str]:
        groups: dict[tuple[str, int], list[tuple[str, int]]] = {}
        for ref in refs:
            try:
                folder, validity, uid = ref.rsplit(':', 2)
                validity_num = int(_uid_arg(validity))
                uid_num = int(_uid_arg(uid))
                _folder_arg(folder)
            except (AttributeError, ValueError):
                continue
            if not folder:
                continue
            groups.setdefault((folder, validity_num), []).append((ref, uid_num))
        succeeded: list[str] = []
        for (folder, validity), entries in groups.items():
            with self._imap() as imap:
                if imap.select(_folder_arg(folder), readonly=False)[0] != 'OK':
                    continue
                if _response_number(imap, 'UIDVALIDITY') != validity:
                    continue
                for ref, uid in entries:
                    data = _require_ok(imap.uid('STORE', _uid_arg(uid), '+FLAGS', r'(\Seen)'), 'UID STORE') or []
                    if any(isinstance(line, bytes) and (match := _FETCH_UID.search(line)) and int(match[1]) == uid
                           and (flags := _FETCH_FLAGS.search(line)) and rb'\seen' in flags[1].lower().split()
                           for line in data):
                        succeeded.append(ref)
        return succeeded

    async def mark_seen_batch(self, item_ids: list[str]) -> list[str]:
        """Not a model tool: the scheduler marks batches of mail read in one session per folder."""
        return await asyncio.to_thread(self._mark_seen_batch, list(item_ids))

    async def mark_seen(self, item_id: str) -> bool:
        """Not a model tool: the scheduler marks mail read once the owner has been shown it."""
        return await asyncio.to_thread(self._mark_seen, item_id)

    def _move(self, ref: str, folder: str, *, create: bool = False) -> str:
        destination = _folder_arg(folder)
        with self._imap() as imap:
            _, _, uid = _select_ref(imap, ref, readonly=False)
            if uid not in self._search(imap, 'UID', _uid_arg(uid)):
                raise _EmailChanged()
            if create and folder not in (name for _, name in _listed_folders(_require_ok(imap.list(), 'LIST'))):
                imap.create(destination)  # A concurrent filing operation may have created it already.
            _require_ok(imap.uid('MOVE', _uid_arg(uid), destination), 'UID MOVE')
        return f'Moved to {folder}.'

    async def move_email(self, ref: str, folder: str) -> str:
        try:
            return await asyncio.to_thread(self._move, ref, folder)
        except _EmailChanged as exc:
            return str(exc)

    async def file_low(self, ref: str) -> str:
        """Not a model tool: the scheduler files low-priority bulk mail on its own."""
        return await asyncio.to_thread(self._move, ref, self.low_folder, create=True)

    def _missing_in_inbox(self, refs: list[str]) -> list[str]:
        candidates: list[tuple[str, int, int]] = []
        for ref in refs:
            try:
                folder, validity, uid = ref.rsplit(':', 2)
                if folder != 'INBOX':
                    continue
                candidates.append((ref, int(_uid_arg(validity)), int(_uid_arg(uid))))
            except (AttributeError, ValueError):
                continue
        if not candidates:
            return []
        with self._imap() as imap:
            _require_ok(imap.select('INBOX', readonly=True), 'SELECT INBOX')
            current_validity = _response_number(imap, 'UIDVALIDITY')
            if not current_validity:
                raise imaplib.IMAP4.error('SELECT did not report UIDVALIDITY')
            missing = [ref for ref, validity, _ in candidates if validity != current_validity]
            same_validity = [(ref, uid) for ref, validity, uid in candidates if validity == current_validity]
            present: set[int] = set()
            for offset in range(0, len(same_validity), 200):
                batch = same_validity[offset:offset + 200]
                present.update(self._search(imap, 'UID', ','.join(_uid_arg(uid) for _, uid in batch)))
            missing.extend(ref for ref, uid in same_validity if uid not in present)
        return missing

    async def missing_in_inbox(self, refs: list[str]) -> list[str]:
        """Not a model tool: /inbox drops rows whose email left INBOX on the server."""
        return await asyncio.to_thread(self._missing_in_inbox, list(refs))

    def _compose(self, to, subject, body, in_reply_to, imap) -> EmailMessage:
        message = EmailMessage(policy=policy.SMTP)
        message['From'] = self.user
        message['To'] = to
        message['Subject'] = subject
        message['Date'] = format_datetime(datetime.now(_UTC))
        message['Message-ID'] = make_msgid()
        if not message['To'].addresses or message['To'].defects:
            raise ValueError('Expected one or more valid To addresses')
        message.set_content(body)
        if in_reply_to:  # Models often send "" for an optional reference.
            self._thread(message, in_reply_to, imap)
        return message

    @staticmethod
    def _thread(message, ref, imap):
        _, _, uid = _select_ref(imap, ref, readonly=True)
        fetched = _fetch(imap, uid, '(UID BODY.PEEK[HEADER.FIELDS (MESSAGE-ID REFERENCES IN-REPLY-TO)])')
        if fetched is None:
            raise _EmailChanged()
        parent = BytesParser(policy=policy.default).parsebytes(fetched[1], headersonly=True)
        parent_id = _MESSAGE_ID.search(_header(parent, 'Message-ID'))
        if parent_id is not None:
            references = _MESSAGE_ID.findall(_header(parent, 'References'))
            if not references:
                references = _MESSAGE_ID.findall(_header(parent, 'In-Reply-To'))
            references.append(parent_id[0])
            message['In-Reply-To'] = parent_id[0]
            message['References'] = ' '.join(dict.fromkeys(references))

    def _draft(self, to, subject, body, in_reply_to) -> str:
        with self._imap() as imap:
            message = self._compose(to, subject, body, in_reply_to, imap)
            status, entries = imap.list()
            folder = self.profile.drafts_folder
            if status == 'OK':
                folder = next((name for flags, name in _listed_folders(entries)
                               if rb'\drafts' in flags and rb'\noselect' not in flags), folder)
            _require_ok(imap.append(_folder_arg(folder), r'(\Draft)', None, message.as_bytes()), 'APPEND Drafts')
        log.info('Saved a draft in the Drafts folder')  # No recipient, subject, or body in logs.
        return (f'Saved in {folder} in {self.profile.provider_name}. '
                'The draft was not sent. The owner must open it there and press Send.')

    async def save_draft(self, to: str, subject: str, body: str, in_reply_to: str | None = None) -> str:
        try:
            return await asyncio.to_thread(self._draft, to, subject, body, in_reply_to)
        except _EmailChanged as exc:
            return str(exc)

    def _health(self) -> str:
        try:
            with self._imap() as imap:
                count, *_ = _require_ok(imap.select('INBOX', readonly=True), 'SELECT INBOX')
            return f'ok {int(count)} messages in INBOX'
        except (imaplib.IMAP4.error, OSError, ValueError) as error:
            return f'email unavailable ({type(error).__name__})'

    async def health(self) -> str:
        return await asyncio.to_thread(self._health)

    def tools(self) -> list[Tool]:
        string = {'type': 'string'}
        ref = {'type': 'string', 'description': 'Full email reference (folder:UIDVALIDITY:UID)'}
        folder = {'type': 'string', 'default': 'INBOX'}
        limit = {'type': 'integer', 'minimum': 1, 'default': 10}
        compose = {'to': string, 'subject': string, 'body': string, 'in_reply_to': ref}

        return [
            Tool('search_email', 'Bare words match sender or subject, with fuzzy ranking when no literal match is found. '
                 'Use from:, subject:, and since:YYYY-MM-DD for literal filters. Use text: to search message bodies. '
                 'Returns the reference, sender, subject and date. Use the full reference with read_email for the message text.',
                 tool_schema({'query': string, 'folder': folder, 'limit': limit}, 'query'), self.search_email),
            Tool('read_email', 'Read an email by its full reference.',
                 tool_schema({'ref': ref}, 'ref'), self.read_email),
            Tool('list_unread', 'List the newest unread inbox emails.', tool_schema({'limit': limit}), self.list_unread),
            Tool('list_folders', 'List email folder names.', tool_schema({}), self.list_folders),
            Tool('mark_read', 'Mark an email as read by its full reference.', tool_schema({'ref': ref}, 'ref'), self.mark_read, True),
            Tool('move_email', 'Move an email by its full reference to the destination folder.',
                 tool_schema({'ref': ref, 'folder': string}, 'ref', 'folder'), self.move_email, True),
            Tool('save_draft', 'Save a draft in the mailbox. Optional in_reply_to is the full parent email reference. '
                 f'The draft is not sent. The owner must open it in {self.profile.provider_name} and press Send. '
                 'Follow the writing style profile (greeting, sign-off, length) when there is one.',
                 tool_schema(compose, 'to', 'subject', 'body'), self.save_draft),
        ]
