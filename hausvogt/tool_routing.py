"""Choose a fixed set of chat tools from explicit routing cues."""

import re


_GROUP_CUES = {
    "mail": re.compile(
        r"\b(?:e-?mails?|mail(?:box(?:es)?|s)?|inbox(?:es)?|unread|draft(?:s|ing)?|"
        r"repl(?:y|ies|ying)|archiv(?:e|ed|ing)|unsubscribe|senders?|spam|sent folder)\b|"
        r"\bfrom:|\bmark\b[^.?!\n]{0,60}\b(?:un)?read\b",
        re.I,
    ),
    "calendar": re.compile(
        r"\b(?:calendars?|agenda|schedul(?:e|ing)|appointments?|"
        r"(?:upcoming|next|my|what|which|any) (?:meetings?|events?)|(?:book|add) (?:an? )?(?:meeting|event)|"
        r"(?:am i|will i be) free|(?:what(?:['’]s| is) on|anything on) "
        r"(?:today|tomorrow|(?:this |next )?(?:mon|tues|wednes|thurs|fri|satur|sun)day|"
        r"(?:[01]?\d|2[0-3]):[0-5]\d|(?:1[0-2]|[1-9])\s*[ap]\.?m\.?))\b",
        re.I,
    ),
    "notes": re.compile(r"\b(?:notes?|obsidian|vault|journal)\b", re.I),
    "workspace": re.compile(r"\b(?:workspace|web\s*page|(?:fetch|open|read) (?:the |a )?url)\b|https://", re.I),
    "memory": re.compile(
        r"\b(?:to-?dos?|tasks?|remind(?:s|ed|ers?|ing)?|remember|forget|(?:saved|my) facts)\b", re.I,
    ),
    "style": re.compile(r"\b(?:writing style|style profile|my style|writing preferences)\b", re.I),
}
_MAIL_QUOTE = re.compile(r'(?im)(?:^from:|"from"\s*:|\bquote this and reply\b)')
_REQUEST_CLAUSE = re.compile(
    r"\b(?:and(?:\s+then)?|also|then)\s+(?=(?:check|find|list|look up|propose|show)\b)", re.I,
)
_IMPLICIT_LOOKUP = re.compile(r"\b(?:pickup|(?:where|when) (?:is|was)|what time|location)\b", re.I)
_EXPLICIT_CALENDAR = re.compile(r"\b(?:calendars?|agenda)\b", re.I)


def route_tool_group(text: str, quoted: str = "") -> str | None:
    """Return one group for a clear request and None for the full tool set."""
    matches = {group for group, cue in _GROUP_CUES.items() if cue.search(text) or cue.search(quoted)}
    if _MAIL_QUOTE.search(quoted):
        matches.add("mail")
    # The transport supplies quote text alone, so even a clipped push can be a mail reference.
    if quoted.strip() and matches != {"mail"}:
        return None
    if len(matches) != 1:
        return None
    [group] = matches
    clauses = _REQUEST_CLAUSE.split(text)
    if len(clauses) > 1 and any(not _GROUP_CUES[group].search(clause) for clause in clauses):
        return None
    if group == "calendar" and _IMPLICIT_LOOKUP.search(text) and not _EXPLICIT_CALENDAR.search(text):
        # A calendar-shaped question can be asking about a detail from a recent email.
        return None
    return group
