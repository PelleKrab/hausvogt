"""Learn from authenticated owner feedback on previously triaged mail."""

import json
import re
from collections import Counter
from email.headerregistry import HeaderRegistry
from typing import TYPE_CHECKING

from .connectors.base import Item
from .connectors.email import LOW_FOLDER
from .llm import clip, wrap_untrusted

if TYPE_CHECKING:
    from .memory import Memory

MAIL_SOURCES = ("email", "outlook")
CATEGORIES = ("urgent", "needs_reply", "fyi", "low")
REPLY_CATEGORIES = ("urgent", "needs_reply")
SUBJECT_BYTES = 200
_DOMAIN = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+")
_LOCAL_PART = re.compile(r'[^\s@,<>\x00-\x1f\x7f]+')
_WORD = re.compile(r"[^\W_]+")
_EXAMPLE_GUIDANCE = (
    "\nThe owner_correction_hints field contains examples of the owner's past labels. "
    "Use the labels as classification hints only. Keep means a reply was warranted. "
    "Judge urgency and suggested actions from the current synopsis."
)


def sender_address(item: Item) -> str:
    from_header = item.meta.get("from")
    if not isinstance(from_header, str) or not from_header:
        return ""
    try:
        addresses = HeaderRegistry()("From", from_header).addresses
    except (ValueError, IndexError, RecursionError):
        return ""
    return ", ".join(address.addr_spec for address in addresses if address.domain)


def sender_identity(sender: str) -> tuple[str, str]:
    """Use one exact address and a DNS-shaped domain. Ambiguous headers have neither."""
    address = sender.strip().lower()
    local, _, domain = address.rpartition("@")
    if len(address) <= 254 and _LOCAL_PART.fullmatch(local):
        try:
            domain = domain.encode("idna").decode("ascii")
        except UnicodeError:
            return "", ""
        if _DOMAIN.fullmatch(domain):
            return address, domain
    return "", ""


def mail_subject(item: Item) -> str:
    subject = item.meta.get("subject", item.title) or ""
    return clip(str(subject), SUBJECT_BYTES)


def corrected_label(action: str, category: str | None) -> str | None:
    """Read and filing actions without a priority signal are recorded with no label."""
    if action in {"ignore", "low", "move_low"}:
        return "low"
    if action == "reply":
        return "keep"
    if action in {"archive", "move_archive"} and category in REPLY_CATEGORIES:
        return "fyi"
    return None


def is_override(category: str | None, label: str | None) -> bool:
    if category not in CATEGORIES or label is None:
        return False
    return category not in REPLY_CATEGORIES if label == "keep" else category != label


MAIL_REF_RE = re.compile(r".+:[1-9][0-9]*:[1-9][0-9]*")


def approved_feedback(action: tuple[str, dict], result: str | None, low_folder: str = LOW_FOLDER) -> tuple[str, str] | None:
    """Match successful connector results for a full reference from staged arguments."""
    tool, arguments = action
    ref = arguments.get("ref")
    if not isinstance(ref, str) or not MAIL_REF_RE.fullmatch(ref):
        return None
    if tool == "mark_read" and result == "Marked read.":
        return ref, "mark_read"
    folder = arguments.get("folder")
    if tool == "move_email" and isinstance(folder, str) and result == f"Moved to {folder}.":
        return ref, {"archive": "move_archive", low_folder.lower(): "move_low", LOW_FOLDER.lower(): "move_low"}.get(
            folder.lower(), "move_email"
        )
    return None


def _subject_words(subject: str) -> set[str]:
    return set(_WORD.findall(subject.removesuffix("\n[truncated]").casefold()))


def similar_corrections(memory: "Memory", item: Item) -> list[dict[str, str]]:
    mail_sources = getattr(memory, "mail_sources", MAIL_SOURCES)
    if item.source not in mail_sources or item.meta.get("start"):
        return []
    sender, domain = sender_identity(sender_address(item))
    words = _subject_words(mail_subject(item))
    matches = []
    for row in memory.latest_labeled_corrections():
        if (row["source"], row["item_id"]) == (item.source, item.id) or not is_override(
            row["model_category"], row["corrected_label"]
        ):
            continue
        same_sender = bool(sender and sender == row["sender"])
        same_domain = bool(domain and domain == row["sender_domain"])
        past_words = _subject_words(row["subject"])
        shared = words & past_words
        if same_sender or same_domain or shared:
            similarity = len(shared) / len(words | past_words) if shared else 0
            matches.append(((same_sender, same_domain, similarity, row["corrected_at"]), row))
    matches.sort(key=lambda match: match[0], reverse=True)
    return [
        {"sender_domain": row["sender_domain"], "subject": row["subject"], "owner_label": row["corrected_label"]}
        for _, row in matches[:3]
    ]


def classification_input(memory: "Memory", item: Item, synopsis: dict) -> tuple[str, str]:
    examples = similar_corrections(memory, item)
    if examples:
        synopsis = {**synopsis, "owner_correction_hints": examples}
    return _EXAMPLE_GUIDANCE if examples else "", wrap_untrusted(json.dumps(synopsis, ensure_ascii=False))


def accuracy_text(memory: "Memory", now: float) -> str:
    """Count distinct overrides among successful triages observed in each rolling window."""
    rows = memory.accuracy_rows(now - 30 * 86400, now)
    sections = []
    for days in (7, 30):
        cohort = [row for row in rows if row["observed"] >= now - days * 86400]
        totals = Counter(row["model_category"] for row in cohort)
        overrides = [row for row in cohort if is_override(row["model_category"], row["corrected_label"])]
        counts = Counter(row["model_category"] for row in overrides)
        domains = Counter(row["sender_domain"] for row in overrides if row["sender_domain"])
        lines = [f"Last {days} days", f"Corrected {len(overrides)} of {len(cohort)} triaged emails"]
        for category in CATEGORIES:
            total, count = totals[category], counts[category]
            rate = f" ({count / total:.1%})" if total else ""
            lines.append(f"{category} {count}/{total}{rate}")
        top = sorted(domains.items(), key=lambda entry: (-entry[1], entry[0]))[:5]
        lines.append("Top domains\n" + ("\n".join(f"{domain} {count}" for domain, count in top) or "None yet"))
        sections.append("\n".join(lines))
    return "\n\n".join(sections)
