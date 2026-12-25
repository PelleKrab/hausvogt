"""Proton Mail Bridge connector."""

from __future__ import annotations

import logging
import asyncio
import base64
import codecs
import hashlib
import imaplib
import json
import math
import re
import shlex
import ssl
from collections import ChainMap
from collections.abc import Callable
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone
from difflib import SequenceMatcher
from email import errors, policy
from email.message import EmailMessage, Message
from email.parser import BytesFeedParser, BytesHeaderParser
from email.utils import format_datetime, make_msgid, parseaddr, parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

import css_inline
from bs4 import BeautifulSoup, CData, NavigableString, Tag
from bs4.builder import HTMLParserTreeBuilder
from tinycss2 import parse_component_value_list, parse_declaration_list
from tinycss2.color4 import parse_color

from ..llm import is_invisible
from .base import Connector, Item, Tool, tool_schema, write_private_atomic


_UTC = timezone.utc
_MONTHS = 'Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec'.split()
log = logging.getLogger(__name__)
_INTERNAL_DATE = re.compile(rb'\bINTERNALDATE "([^"]+)"', re.I)
_FETCH_SIZE = re.compile(rb'\bRFC822\.SIZE (\d+)\b', re.I)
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
_MAX_HEADER_BYTES = 64 * 1024
_HEADER_RANGE = f'<0.{_MAX_HEADER_BYTES}>'
_LIST_HEADERS = f'(UID BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE)]{_HEADER_RANGE})'
EMAIL_CHANGED = 'This email changed on the server; run /inbox again'
_MESSAGE_ID = re.compile(r'<[\x21-\x3b=\x3f-\x7e]+>')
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
_MAX_HTML_CHARS = 1024 * 1024
_MAX_HTML_ELEMENTS = 16_384
_MAX_HTML_DEPTH = 512
_MAX_HTML_TAG_CHARS = 32 * 1024
_MAX_CSS_CHARS = 256 * 1024
_MAX_CSS_WORK = 160 * 1024 * 1024
_MAX_CSS_MERGES = 500_000_000
_MAX_INLINED_CHARS = 2 * 1024 * 1024
_HTML_OMITTED = '[HTML body omitted because it could not be safely processed.]'
_CSS_COMMENT = re.compile(r'/\*.*?(?:\*/|\Z)', re.DOTALL)
_DATA_URI = re.compile('data:', re.IGNORECASE)
_DATA_URI_END = re.compile(r'''["'\s<>()]''')
_HTML_START_TAG = re.compile(r"""<(?:[^<>"']++|"[^"]*"|'[^']*')*+>""")
_CSS_ANGLES = {'deg': 360, 'grad': 400, 'rad': math.tau, 'turn': 1}
_VISIBILITY_VARS = {'display', 'visibility', 'font-size', 'opacity'}
_CSS_NUMBER = r'[+-]?(?:[0-9]*\.[0-9]+|[0-9]+\.?)(?:[eE][+-]?[0-9]+)?'
_PATH_POINT = re.compile(rf'[,\s]*+([MmLl]?)\s*+({_CSS_NUMBER})(?:[\s,]++|(?=[+-]))({_CSS_NUMBER})')


def _inline_style(style):
    declarations = {}
    for rule in parse_declaration_list(style, skip_comments=True, skip_whitespace=True):
        if rule.type != 'declaration':
            continue
        # The background shorthand also resets background-color.
        name = rule.name if rule.name.startswith('--') else rule.lower_name
        name = {'background': 'background-color', 'mask': 'mask-image'}.get(name, name)
        previous = declarations.get(name)
        if previous is None or rule.important or not previous.important:
            declarations[name] = rule
    return {
        name: [token for token in rule.value if token.type not in {'whitespace', 'comment'}]
        for name, rule in declarations.items()
    }


_PX_UNITS = {
    'px': 1.0, 'pt': 96.0 / 72.0, 'in': 96.0, 'cm': 96.0 / 2.54, 'mm': 96.0 / 25.4,
    # Approximate a 16px base font and a 1000px viewport.
    'em': 16.0, 'rem': 16.0, 'ch': 8.0, 'ex': 8.0,
    'vw': 10.0, 'vh': 10.0, 'vmin': 10.0, 'vmax': 10.0,
}


def _to_px(value: float, unit: str) -> float | None:
    if value == float('inf'):
        return None
    if not unit:
        return 0.0 if value == 0 else None
    scale = _PX_UNITS.get(unit)
    return value * scale if scale is not None else None


def _resolve_visibility_var(tokens, variables):
    for _ in range(8):
        if len(tokens) != 1 or tokens[0].type != 'function' or tokens[0].lower_name != 'var':
            return tokens
        args = [token for token in tokens[0].arguments if token.type not in {'whitespace', 'comment'}]
        if not args or args[0].type != 'ident' or not args[0].value.startswith('--'):
            break
        value = variables.get(args[0].value)
        if value is not None and len(value) == 1 and value[0].type == 'ident':
            if value[0].lower_value == 'initial':
                value = None
            elif value[0].lower_value in {'inherit', 'unset', 'revert', 'revert-layer'}:
                break
        if value is not None:
            if not value or any(token.type == 'function' and token.lower_name == 'var' for token in value):
                break
            tokens = value
        elif len(args) >= 3 and args[1] == ',':
            tokens = args[2:]
        else:
            break
    return None


def _linear_path_has_zero_area(path):
    path = path.strip().removesuffix('z').removesuffix('Z').rstrip()
    if not path:
        return True
    if path[0] not in 'Mm':
        return False
    points = []
    end = 0
    command = 'M'
    while end < len(path):
        match = _PATH_POINT.match(path, end)
        if match is None or (points and match[1] in ('M', 'm')):
            return False
        end = match.end()
        command = match[1] or command
        x, y = float(match[2]), float(match[3])
        if points and command == 'l':
            x, y = x + points[-1][0], y + points[-1][1]
        points.append((x, y))
        command = {'M': 'L', 'm': 'l'}.get(command, command)
    x, y = points[0]
    vectors = [(px - x, py - y) for px, py in points[1:]]
    dx, dy = next(((px, py) for px, py in vectors if px or py), (0, 0))
    return all(dx * py == dy * px for px, py in vectors)


def _transparent_gradient(token):
    if token.type != 'function' or token.lower_name.removeprefix('repeating-') not in {
        'linear-gradient', 'radial-gradient', 'conic-gradient',
    }:
        return False
    stops = [[]]
    for arg in token.arguments:
        if arg == ',':
            stops.append([])
        elif arg.type not in {'whitespace', 'comment'}:
            stops[-1].append(arg)
    if stops[0]:
        first = stops[0][0]
        if ((first.type == 'dimension' and first.lower_unit in _CSS_ANGLES)
                or (first.type == 'ident' and first.lower_value in {
                    'to', 'at', 'from', 'in', 'circle', 'ellipse',
                    'closest-side', 'farthest-side', 'closest-corner', 'farthest-corner',
                })):
            stops.pop(0)
    colors = [_css_color(stop[:1]) for stop in stops if stop and stop[0].type not in {'percentage', 'dimension'}]
    return len(colors) >= 2 and all(color is not None and color.alpha == 0 for color in colors)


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

    def function_args(token, name, *, keep_commas=False):
        if token.type != 'function' or token.lower_name != name:
            return []
        return [arg for arg in token.arguments
                if arg.type not in {'whitespace', 'comment'} and (keep_commas or arg != ',')]

    def polygon_clips_to_zero(token):
        args = function_args(token, 'polygon', keep_commas=True)
        if (len(args) >= 2 and args[0].type == 'ident'
                and args[0].lower_value in {'evenodd', 'nonzero'} and args[1] == ','):
            args = args[2:]
        if len(args) < 8 or len(args) % 3 != 2 or any(arg != ',' for arg in args[2::3]):
            return False
        coordinates = []
        for axis in (args[::3], args[1::3]):
            values = [numeric_value(arg) for arg in axis]
            if any(value == float('inf') or (value != 0 and not unit) for value, unit in values):
                return False
            # Zero is the same in every unit. Other coordinates must be comparable.
            if len({unit for value, unit in values if value != 0}) > 1:
                return False
            coordinates.append([value for value, _ in values])
        points = list(zip(*coordinates))
        return sum(x1 * y2 - x2 * y1 for (x1, y1), (x2, y2) in zip(points, points[1:] + points[:1])) == 0

    def matrix_collapses_axis(token):
        for name, size, stride in (('matrix', 6, 2), ('matrix3d', 16, 4)):
            args = function_args(token, name)
            if len(args) == size and all(arg.type == 'number' for arg in args):
                if name == 'matrix':
                    a, b, c, d, _, _ = (arg.value for arg in args)
                    return a * d - b * c == 0
                return any(all(arg.value == 0 for arg in args[start:start + stride])
                           for start in (0, stride))
        return False

    def clips_to_zero(name, function):
        tokens = style.get(name, ())
        if len(tokens) != 1:
            return False
        args = function_args(tokens[0], function)
        if function == 'path':
            return (bool(args) and args[-1].type == 'string'
                    and _linear_path_has_zero_area(args[-1].value))
        if function == 'xywh':
            return len(args) >= 4 and any(numeric_value(arg)[0] == 0 for arg in args[2:4])
        if function == 'rect':
            return len(args) == 4 and all(numeric_value(arg)[0] == 0 for arg in args)
        if function == 'circle':
            return bool(args) and numeric_value(args[0])[0] == 0
        if function == 'ellipse':
            return len(args) >= 2 and any(numeric_value(arg)[0] == 0 for arg in args[:2])
        for index, arg in enumerate(args):
            if arg.type == 'ident' and arg.lower_value == 'round':
                args = args[:index]
                break
        if not 1 <= len(args) <= 4 or any(arg.type != 'percentage' for arg in args):
            return False
        top = args[0]
        right = args[1] if len(args) >= 2 else top
        bottom = args[2] if len(args) >= 3 else top
        left = args[3] if len(args) == 4 else right
        return top.value + bottom.value >= 100 or left.value + right.value >= 100

    def low_opacity(value, unit):
        return value < (10 if unit == '%' else 0.1)

    def tiny_font(value, unit):
        px = _to_px(value, unit)
        return value == 0 or (unit == '%' and value < 25) or (px is not None and px < 4)

    def tiny_calculated_font(token):
        args = function_args(token, 'calc')
        if not args or len(args) % 2 == 0 or any(arg not in ('+', '-') for arg in args[1::2]):
            return False
        total = 0
        for op, arg in zip(('+', *args[1::2]), args[::2]):
            value, unit = numeric_value(arg)
            px = value * 0.16 if unit == '%' else value * 6 if unit in {'vw', 'vh', 'vmin', 'vmax'} else _to_px(value, unit)
            if px is None:
                return False
            total += px if op == '+' else -px
        return total < 4

    def collapses_scale(arg):
        return abs(numeric_value(arg)[0]) <= (1 if arg.type == 'percentage' else 0.01)

    def far_offscreen(arg):
        px = _to_px(*numeric_value(arg))
        return px is not None and abs(px) > 1000

    def edge_on_rotation(token):
        for name in ('rotatex', 'rotatey'):
            args = function_args(token, name)
            if len(args) == 1:
                value, unit = numeric_value(args[0])
                return (unit in _CSS_ANGLES and math.isfinite(value)
                        and math.isclose(value / _CSS_ANGLES[unit] % 0.5, 0.25, abs_tol=1e-8))
        return False

    def clipped_dimension(name):
        value, unit = number(name)
        px = _to_px(value, unit)
        return value == 0 or (px is not None and 0 < px <= 2)

    font = style.get('font', ())
    if '/' in font:
        font = font[:font.index('/')]
    transforms = style.get('transform', ())
    mask = [token for token in style.get('mask-image', ()) if token != ',']
    zoom, zoom_unit = number('zoom')
    positioned = keyword('position') in (['absolute'], ['fixed'])
    return (
        tag.has_attr('hidden') or tag.get('aria-hidden', '').strip().lower() == 'true'
        or keyword('display') == ['none'] or keyword('visibility') in (['hidden'], ['collapse'])
        or keyword('content-visibility') == ['hidden']
        or low_opacity(*number('opacity'))
        or (abs(zoom) <= (1 if zoom_unit == '%' else 0.01))
        or any(collapses_scale(arg) for arg in style.get('scale', ())[:2])
        or any(far_offscreen(arg) for arg in style.get('translate', ())[:2])
        or any(edge_on_rotation(token) for token in transforms)
        or (mask and all(_transparent_gradient(layer) for layer in mask))
        or any(low_opacity(*numeric_value(args[0])) for token in style.get('filter', ())
               if len(args := function_args(token, 'opacity')) == 1)
        # Zero/tiny font size also covers zero-font, zero-line-height preheaders.
        or tiny_font(*number('font-size'))
        or any(tiny_calculated_font(token) for token in style.get('font-size', ())
               if token.type == 'function' and token.lower_name == 'calc')
        or (not style.get('font-size') and any(tiny_font(*numeric_value(token)) for token in font))
        or any(any(value in {'hidden', 'clip'} for value in keyword(overflow))
               and any(clipped_dimension(name) for name in dimensions)
               for overflow, dimensions in (
                   ('overflow', ('height', 'max-height', 'width', 'max-width')),
                   ('overflow-x', ('width', 'max-width')),
                   ('overflow-y', ('height', 'max-height')),
               ))
        or (number('line-height')[0] == 0
            and any(value in {'hidden', 'clip'} for value in (keyword('overflow-y') or keyword('overflow')[-1:])))
        or clips_to_zero('clip', 'rect') or clips_to_zero('clip-path', 'inset')
        or clips_to_zero('clip-path', 'circle') or clips_to_zero('clip-path', 'ellipse')
        or clips_to_zero('clip-path', 'path') or clips_to_zero('clip-path', 'xywh')
        or any(polygon_clips_to_zero(token) for token in style.get('clip-path', ()))
        or any(matrix_collapses_axis(token) for token in transforms)
        or any(collapses_scale(arg)
               for token in transforms for fn in ('scale', 'scalex', 'scaley', 'scale3d')
               for arg in function_args(token, fn)[:2])
        or any(far_offscreen(arg)
               for token in transforms for fn in ('translate', 'translatex', 'translatey')
               for arg in function_args(token, fn))
        or (positioned and (
            min(number('left')[0], number('top')[0]) < 0
            or any((px := _to_px(*number(prop))) is not None and abs(px) > 1000
                   for prop in ('left', 'right', 'top', 'bottom'))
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


class _HTMLLimit(ValueError):
    pass


class _HTMLBudget(HTMLParser):
    def __init__(self, html, char_limit, element_limit):
        if len(html) > char_limit or html.count('<') > 2 * element_limit:
            raise _HTMLLimit
        super().__init__(convert_charrefs=False)
        self.tags = []
        self.elements = 0
        self.element_limit = element_limit
        self.feed(html)
        self.close()

    def parse_starttag(self, i):
        if not _HTML_START_TAG.match(self.rawdata, i, i + _MAX_HTML_TAG_CHARS):
            raise _HTMLLimit
        return super().parse_starttag(i)

    def handle_startendtag(self, tag, attrs):
        self.elements += 1
        if self.elements > self.element_limit or len(attrs) > 64:
            raise _HTMLLimit

    def handle_starttag(self, tag, attrs):
        self.handle_startendtag(tag, attrs)
        if tag not in HTMLParserTreeBuilder.DEFAULT_EMPTY_ELEMENT_TAGS:
            self.tags.append(tag)
            if len(self.tags) > _MAX_HTML_DEPTH:
                raise _HTMLLimit

    def handle_endtag(self, tag):
        if tag in self.tags:
            while self.tags.pop() != tag:
                pass


def _without_inline_data(html):
    parts = []
    start = search_from = 0
    remaining = _MAX_HTML_CHARS
    while match := _DATA_URI.search(html, search_from, start + remaining + 5):
        delimiter = _DATA_URI_END.search(html, match.end())
        search_from = delimiter.start() if delimiter else len(html)
        if search_from - match.end() >= 1000:
            remaining -= match.start() - start + len('data:,')
            if remaining < 0:
                raise _HTMLLimit
            parts.extend((html[start:match.start()], 'data:,'))
            start = search_from
    if len(html) - start > remaining:
        raise _HTMLLimit
    if not parts:
        return html
    parts.append(html[start:])
    return ''.join(parts)


def _inline_html(html):
    html = _without_inline_data(html)
    budget = _HTMLBudget(html, _MAX_HTML_CHARS, _MAX_HTML_ELEMENTS)
    source = BeautifulSoup(html, 'html.parser')
    formatter = source.formatter_for_name('minimal')
    parts = []
    css_parts = []

    def serialize(tag, in_head=False, depth=0):
        if depth > _MAX_HTML_DEPTH:
            raise _HTMLLimit
        for node in tag.children:
            if not isinstance(node, Tag):
                if not in_head:
                    parts.append(node.output_ready(formatter))
                continue
            if node.name in _EMBEDDED_TAGS:
                continue
            if node.name == 'head' or (in_head and node.name != 'style'):
                serialize(node, True, depth + 1)
                continue
            if node.name == 'style':
                css_parts.extend(node.strings)
            node.attrs.pop('data-css-inline', None)
            parts.append(node._format_tag('utf-8', formatter, opening=True))
            if not node.is_empty_element:
                serialize(node, depth=depth + 1)
                parts.append(node._format_tag('utf-8', formatter, opening=False))

    serialize(source)
    css = ';'.join(css_parts)
    if len(css) > _MAX_CSS_CHARS or len(css) * budget.elements > _MAX_CSS_WORK:
        raise _HTMLLimit
    properties = {re.split(r'[\s{};]', part.rstrip())[-1] for part in _CSS_COMMENT.sub('', css).split(':')}
    if len(properties) ** 2 * budget.elements > _MAX_CSS_MERGES:
        raise _HTMLLimit
    return css_inline.inline(''.join(parts), load_remote_stylesheets=False)


def _html_to_text(html: str) -> str:
    parts = []

    def render(tag, foreground, background, line_height, variables, depth=0, text_fill=None):
        if depth > _MAX_HTML_DEPTH:
            raise _HTMLLimit
        if tag.name in _HIDDEN_TAGS:
            return False, False
        style = _inline_style(tag.get('style', ''))
        local_variables = {name: value for name, value in style.items() if name.startswith('--')}
        if local_variables:
            variables = variables.new_child(local_variables)
        for name in _VISIBILITY_VARS & style.keys():
            if any(token.type == 'function' and token.lower_name == 'var' for token in style[name]):
                resolved = _resolve_visibility_var(style[name], variables)
                if resolved is None:
                    return False, False
                style[name] = resolved
        if 'line-height' in style:
            height = style['line-height']
        elif 'font' in style:
            font = style['font']
            height = font[font.index('/') + 1:font.index('/') + 2] if '/' in font else []
        else:
            height = line_height
        if len(height) == 1 and height[0].type == 'ident' and height[0].lower_value in {'inherit', 'unset'}:
            height = line_height
        style['line-height'] = height
        if _hides_element(tag, style):
            return False, False
        classes = {name.lower() for name in tag.get('class', ())}
        classes.add(tag.get('id', '').lower())
        if classes & _REPLY_HEADERS:
            return True, False
        if classes & _QUOTE_CLASSES:
            return False, False

        color = _css_color(style.get('color', ()))
        if color is None and tag.name == 'font' and tag.has_attr('color'):
            color = _css_color(parse_component_value_list(tag['color']))
        foreground = color or foreground
        paint = _css_color(style.get('background-color', ()))
        if not style.get('background-color') and tag.has_attr('bgcolor'):
            paint = _css_color(parse_component_value_list(tag['bgcolor']))
        if paint is not None:
            background = _over(paint, background)
        fill = style.get('-webkit-text-fill-color', ())
        if len(fill) == 1 and fill[0].type == 'ident' and fill[0].lower_value in {'initial', 'currentcolor'}:
            text_fill = None
        else:
            text_fill = _css_color(fill) or text_fill
        visible_color = _over(text_fill or foreground, background)
        visible = max(abs(front - back) for front, back in zip(visible_color, background)) > 16 / 255
        if tag.name in _BLOCK_TAGS:
            parts.append('\n')
        stop = has_text = False
        for node in tag.children:
            if isinstance(node, Tag):
                stop, child_has_text = render(node, foreground, background, height, variables, depth + 1, text_fill)
                has_text |= child_has_text
                if stop:
                    break
            elif visible and type(node) in {NavigableString, CData}:
                parts.append(re.sub(r'\s+', ' ', node) if type(node) is NavigableString else str(node))
                has_text |= bool(node.strip())
        if tag.name == 'a' and has_text and (host := _link_host(tag.get('href', ''))):
            parts.append(f' [{host}]')
        if tag.name in _BLOCK_TAGS and tag.name not in {'br', 'hr'}:
            parts.append('\n')
        return stop, has_text

    try:
        inlined = _inline_html(html)
        _HTMLBudget(inlined, _MAX_INLINED_CHARS, _MAX_HTML_ELEMENTS + 3)
        soup = BeautifulSoup(inlined, 'html.parser')
        render(soup, *_DEFAULT_COLORS, (), ChainMap())
    except (ValueError, AssertionError, OverflowError, RecursionError, css_inline.InlineError):
        return _HTML_OMITTED
    return ''.join(parts)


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
                if codecs.lookup(encoding).name in {'punycode', 'idna'}:
                    continue
                return payload.decode(encoding)
            except (LookupError, UnicodeError):
                continue
    return payload.decode('utf-8', errors='replace')


_MAX_MAIL_BYTES = 40 * 1024 * 1024
_MAX_PLAIN_CHARS = 1024 * 1024
_MAX_MAIL_LINE_ENDINGS = 1_500_000
_MAX_TOTAL_HEADER_BYTES = 256 * 1024
_MAX_MIME_PARTS = 512
_MAX_MIME_DEPTH = 32
_EMAIL_OMITTED = '[Email body omitted because it could not be safely processed.]'
_MAIL_ERRORS = (errors.MessageError, ValueError, LookupError, TypeError, OverflowError, RecursionError, AssertionError)
_ADDRESS_HEADERS = {'from', 'to', 'cc', 'bcc', 'reply-to', 'sender'}
_READ_HEADERS = _ADDRESS_HEADERS | {
    'subject', 'date', 'message-id', 'references', 'in-reply-to', 'list-unsubscribe',
}


class _MailLimit(ValueError):
    pass


class _MailPolicy(policy.EmailPolicy):
    recover = False

    def header_source_parse(self, lines):
        name = lines[0].partition(':')[0].lower()
        if name in _READ_HEADERS or name.startswith('content-'):
            limit = 32768 if name in _ADDRESS_HEADERS or name == 'references' else 8192
            if sum(map(len, lines)) > limit or sum(line.count('=?') for line in lines) > 256:
                if self.recover:
                    return 'X-Header-Omitted', ''
                raise _MailLimit()
        return super().header_source_parse(lines)


_MAIL_POLICY = _MailPolicy()


class _MailParser(BytesFeedParser):
    def __init__(self):
        super().__init__(policy=_MAIL_POLICY)
        self.parts = 0
        self.header_bytes = 0

    def _new_message(self):
        self.parts += 1
        if self.parts > _MAX_MIME_PARTS or len(self._msgstack) >= _MAX_MIME_DEPTH:
            raise _MailLimit()
        super()._new_message()

    def _parse_headers(self, lines):
        length = sum(map(len, lines))
        self.header_bytes += length
        if length > _MAX_HEADER_BYTES or self.header_bytes > _MAX_TOTAL_HEADER_BYTES:
            raise _MailLimit()
        super()._parse_headers(lines)


def _safe_headers(raw: bytes) -> Message:
    try:
        prefix = raw[:_MAX_HEADER_BYTES]
        if len(raw) > len(prefix):
            prefix = prefix[:max(prefix.rfind(b'\r'), prefix.rfind(b'\n')) + 1]
        return BytesHeaderParser(policy=_MAIL_POLICY.clone(recover=True)).parsebytes(prefix)
    except _MAIL_ERRORS:
        return EmailMessage()


def _header(message: Message, name: str) -> str:
    try:
        value = str(message.get(name, ''))
    except _MAIL_ERRORS:
        raw = next((value for key, value in message.raw_items() if key.lower() == name.lower()), '')
        value = ' '.join(str(raw).split())[:500]
    return value.encode('utf-8', 'replace').decode('utf-8')


def parsed_address(value: str) -> str:
    try:
        return parseaddr(value)[1]
    except RecursionError:
        return ''


def clean_body(body: str, *, html: bool = False) -> str:
    if html:
        body = _html_to_text(body)
    return ''.join(char for char in body if not (is_invisible(char) or 0xE0000 <= ord(char) <= 0xE007F))


def parse_email(raw: bytes, uid: int, folder: str = 'INBOX', uidvalidity: int = 0) -> Item:
    """Decode mail into plain text and metadata without any mailbox operations."""
    try:
        if len(raw) > _MAX_MAIL_BYTES or raw.count(b'\n') + raw.count(b'\r') > _MAX_MAIL_LINE_ENDINGS:
            raise _MailLimit()
        parser = _MailParser()
        for offset in range(0, len(raw), _MAX_HEADER_BYTES):
            parser.feed(raw[offset:offset + _MAX_HEADER_BYTES])
        message = parser.close()
        part = message.get_body(preferencelist=('plain', 'html'))
        body = _decode_body(part) if part is not None else ''
        is_html = part is not None and part.get_content_type() == 'text/html'
        if not is_html and len(body) > _MAX_PLAIN_CHARS:
            raise _MailLimit()
        body = clean_body(body, html=is_html)
        return _mail_item(message, trim_reply(body)[:4000], uid, folder, uidvalidity)
    except _MAIL_ERRORS:
        return _omitted_email(raw, uid, folder, uidvalidity)


def _omitted_email(raw, uid, folder, uidvalidity):
    return _mail_item(_safe_headers(raw), _EMAIL_OMITTED, uid, folder, uidvalidity)


def _mail_item(message, body, uid, folder, uidvalidity):
    sender = _header(message, 'From')
    subject = _header(message, 'Subject')
    ref = f'{folder}:{uidvalidity}:{uid}'
    return Item('email', ref, f'{sender}: {subject}', body, {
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


def _fetch_mail(imap, uid: int):
    data = _require_ok(imap.uid('FETCH', _uid_arg(uid), '(UID RFC822.SIZE)'), 'UID FETCH') or []
    for entry in data:
        if isinstance(entry, bytes) and (matched_uid := _FETCH_UID.search(entry)) and int(matched_uid[1]) == uid:
            size = _FETCH_SIZE.search(entry)
            if size is None:
                raise imaplib.IMAP4.error('UID FETCH did not report RFC822.SIZE')
            oversized = int(size[1]) > _MAX_MAIL_BYTES
            fetched = (_fetch(imap, uid, f'(UID FLAGS INTERNALDATE BODY.PEEK[HEADER]{_HEADER_RANGE})')
                       if oversized else _fetch(imap, uid))
            return fetched, oversized
    return None, False


def _message_time(header: bytes, raw: bytes) -> datetime | None:
    internal = _INTERNAL_DATE.search(header)
    try:
        if internal:
            value = internal[1].decode('ascii').replace('-', ' ', 2)
        else:
            value = _header(_safe_headers(raw), 'Date')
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
                fetched, oversized = _fetch_mail(imap, uid)
                if fetched is not None:
                    header, raw = fetched
                    instant = _message_time(header, raw)
                    flags = _FETCH_FLAGS.search(header)
                    seen = flags is not None and rb'\seen' in flags[1].lower().split()
                    if not seen and (instant is None or (instant.timestamp() >= since
                                     and (not first or instant <= now))):
                        decode = _omitted_email if oversized else parse_email
                        items.append(decode(raw, uid, 'INBOX', validity))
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
                    headers[int(matched[1])] = _safe_headers(raw)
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
            fetched, oversized = _fetch_mail(imap, uid)
            if fetched is None:
                raise _EmailChanged()
            decode = _omitted_email if oversized else parse_email
            return json.dumps(asdict(decode(fetched[1], uid, folder, validity)), ensure_ascii=False)

    async def read_email(self, ref: str, strict: bool = False) -> str:
        try:
            return await asyncio.to_thread(self._read, ref, strict)
        except _EmailChanged as exc:
            return str(exc)

    def _unsubscribe_header(self, sender: str) -> str:
        """The List-Unsubscribe header of the sender's newest mail in the inbox or Hausvogt Low. Headers only."""
        target = (parsed_address(sender) or sender.strip()).casefold()
        if not target:
            return ''
        with self._imap() as imap:
            for folder in ('INBOX', self.low_folder):
                status, _ = imap.select(_folder_arg(folder), readonly=True)
                if status != 'OK':
                    continue
                for uid in list(reversed(self._search(imap, 'FROM', _quote(sender))))[:10]:
                    fetched = _fetch(imap, uid, f'(UID BODY.PEEK[HEADER.FIELDS (FROM LIST-UNSUBSCRIBE)]{_HEADER_RANGE})')
                    if not fetched:
                        continue
                    headers = _safe_headers(fetched[1])
                    if parsed_address(_header(headers, 'From')).casefold() != target:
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
        fetched = _fetch(imap, uid, f'(UID BODY.PEEK[HEADER.FIELDS (MESSAGE-ID REFERENCES IN-REPLY-TO)]{_HEADER_RANGE})')
        if fetched is None:
            raise _EmailChanged()
        parent = _safe_headers(fetched[1])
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
