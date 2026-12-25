"""Local SQLite state and the agent's personal memory tools."""

import json
import logging
import re
import sqlite3
from datetime import datetime, time, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from .connectors.base import Item, Tool
from .learning import MAIL_SOURCES, corrected_label, is_override, mail_subject, sender_identity


log = logging.getLogger(__name__)
_URGENT_BODY_PREFIX = re.compile(r"^urgent:\s*", re.IGNORECASE)


def mail_body_digest(text: str) -> str | None:
    """Match the complete body with whitespace and the leading urgency label normalized."""
    body = _URGENT_BODY_PREFIX.sub("", " ".join(text.split()))
    return sha256(body.encode()).hexdigest() if body else None


def local_datetime(value: str, tz: timezone, default_time: time = time.min) -> datetime:
    if len(value) == 10:
        value += f"T{default_time.isoformat()}"
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=tz)


class UntrustedTodoResult(str):
    pass


class Memory:
    TODO_WRITE_TOOLS = frozenset({"add_todo", "complete_todo", "move_todo", "remove_todo"})
    WRITE_TOOLS = TODO_WRITE_TOOLS | frozenset({
        "remember_fact", "forget_fact", "set_reminder", "set_sender_rule", "ignore_email",
    })
    ARCHIVES_BEFORE_LOW = 2
    ACTION_TTL = timedelta(hours=24).total_seconds()
    UNSUBSCRIBE_TTL = timedelta(days=7).total_seconds()
    FOCUS_LIMIT = 3
    LOW_CORRECTIONS_BEFORE_RULE = 3

    def __init__(self, data_dir: Path, tz=timezone.utc, history_turns: int = 12):
        data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.tz = tz
        self.history_turns = history_turns
        self.mail_sources: set[str] = set(MAIL_SOURCES)
        # Installs from before the rename keep their database under its old name.
        legacy = data_dir / "sidekick.sqlite3"
        self.db = sqlite3.connect(legacy if legacy.exists() else data_dir / "hausvogt.sqlite3")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS facts (fact TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS todos (
                id INTEGER PRIMARY KEY, text TEXT NOT NULL, due REAL, done INTEGER DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS reminders (
                id INTEGER PRIMARY KEY, text TEXT NOT NULL, due REAL NOT NULL, sent INTEGER DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS triage (
                source TEXT, item_id TEXT, title TEXT NOT NULL, category TEXT NOT NULL,
                summary TEXT NOT NULL, suggested_action TEXT NOT NULL, observed REAL NOT NULL,
                event_start REAL, all_day INTEGER NOT NULL DEFAULT 0, pushed INTEGER DEFAULT 0,
                PRIMARY KEY (source, item_id)
            );
            CREATE INDEX IF NOT EXISTS triage_event_start ON triage (event_start);
            CREATE INDEX IF NOT EXISTS triage_category_observed ON triage (category, observed);
            CREATE TABLE IF NOT EXISTS triage_corrections (
                source TEXT NOT NULL, item_id TEXT NOT NULL, model_category TEXT, owner_action TEXT NOT NULL,
                corrected_label TEXT, sender TEXT NOT NULL, sender_domain TEXT NOT NULL,
                subject TEXT NOT NULL, corrected_at REAL NOT NULL,
                PRIMARY KEY (source, item_id, owner_action)
            );
            CREATE INDEX IF NOT EXISTS triage_corrections_sender ON triage_corrections (sender);
            CREATE TABLE IF NOT EXISTS chat (
                id INTEGER PRIMARY KEY, user TEXT NOT NULL, assistant TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS pending (
                id TEXT PRIMARY KEY, tool TEXT NOT NULL, arguments TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS signal_approvals (
                number INTEGER PRIMARY KEY AUTOINCREMENT, action_id TEXT NOT NULL UNIQUE
            );
            CREATE TABLE IF NOT EXISTS reply_feedback (
                id INTEGER PRIMARY KEY AUTOINCREMENT, reply_timestamp INTEGER NOT NULL,
                rated_at REAL NOT NULL, positive INTEGER NOT NULL, owner_request TEXT NOT NULL,
                note TEXT NOT NULL DEFAULT '', reaction INTEGER NOT NULL DEFAULT 0
            );
            CREATE UNIQUE INDEX IF NOT EXISTS reply_feedback_reactions
                ON reply_feedback (reply_timestamp, positive) WHERE reaction = 1;
            CREATE TABLE IF NOT EXISTS notices (id TEXT PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS numbered_lists (name TEXT PRIMARY KEY, snapshot TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS senders (
                pattern TEXT PRIMARY KEY, rule TEXT NOT NULL DEFAULT '', archives INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS unsubscribe_snapshots (
                id TEXT PRIMARY KEY, created_at REAL NOT NULL, senders TEXT NOT NULL,
                drafted INTEGER NOT NULL DEFAULT 0, filed INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS unsubscribe_drafts (
                sender TEXT PRIMARY KEY, drafted_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS pending_items (
                source TEXT NOT NULL, item_id TEXT NOT NULL, title TEXT NOT NULL,
                body TEXT NOT NULL, meta TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL, PRIMARY KEY (source, item_id)
            );
        """)
        self._add_column("pending", "created_at", "REAL NOT NULL DEFAULT 0")
        self._add_column("triage", "sender", "TEXT NOT NULL DEFAULT ''")
        self._add_column("triage", "pushed_at", "REAL")
        self._add_column("triage", "unsubscribe", "TEXT NOT NULL DEFAULT ''")
        self._add_column("triage", "filed", "INTEGER NOT NULL DEFAULT 0")
        self._add_column("triage", "file_ref", "TEXT")
        self._add_column("triage", "file_failures", "INTEGER NOT NULL DEFAULT 0")
        self._add_column("triage", "sent", "REAL")
        self._add_column("triage", "ignored", "INTEGER NOT NULL DEFAULT 0")
        self._add_column("triage", "marked_read", "INTEGER NOT NULL DEFAULT 0")
        self._add_column("triage", "triage_failed", "INTEGER NOT NULL DEFAULT 0")
        self._add_column("triage", "mail_body_digest", "TEXT")
        if self._add_column("triage", "model_category", "TEXT"):
            # Older triages only have the category after scheduler rules ran.
            self._write("UPDATE triage SET model_category = category WHERE triage_failed = 0")
        self._add_column("triage", "mail_subject", "TEXT NOT NULL DEFAULT ''")
        self._add_column("senders", "learned_low", "INTEGER NOT NULL DEFAULT 0")
        if self._add_column("todos", "category", "TEXT NOT NULL DEFAULT 'later'"):
            # Existing todos start as longer term unless they're due within a day.
            self._write("UPDATE todos SET category = 'urgent' WHERE due IS NOT NULL AND due < ?",
                        datetime.now(timezone.utc).timestamp() + 86400)
        self._add_column("todos", "focus_day", "TEXT")  # ISO date when it's one of that day's top 3
        self._add_column("todos", "focus_rank", "INTEGER")
        self._add_column("todos", "tainted", "INTEGER NOT NULL DEFAULT 0")
        self._write("""
            WITH ranked AS (
                SELECT id, ROW_NUMBER() OVER (PARTITION BY focus_day ORDER BY focus_rank, id) AS position
                FROM todos WHERE done = 0 AND focus_day IS NOT NULL
            )
            UPDATE todos SET focus_day = NULL, focus_rank = NULL
            WHERE id IN (SELECT id FROM ranked WHERE position > ?)
        """, self.FOCUS_LIMIT)
        self._write("CREATE INDEX IF NOT EXISTS triage_pushed_at ON triage (pushed_at)")
        self._write("CREATE INDEX IF NOT EXISTS triage_ignored_sender ON triage (lower(sender)) "
                    "WHERE ignored = 1 AND source IN ('email', 'outlook')")

    def _add_column(self, table: str, column: str, definition: str) -> bool:
        if all(row["name"] != column for row in self._rows(f"PRAGMA table_info({table})")):
            self._write(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
            return True
        return False

    def close(self):
        self.db.close()

    def _rows(self, sql: str, *args):
        return self.db.execute(sql, args).fetchall()

    def _write(self, sql: str, *args) -> sqlite3.Cursor:
        with self.db:
            return self.db.execute(sql, args)

    def facts(self) -> list[str]:
        return [row["fact"] for row in self._rows("SELECT fact FROM facts ORDER BY rowid")]

    def record_reply_feedback(self, timestamp: int, now: float, positive: bool, request: str,
                              note: str = "", *, reaction: bool = False) -> bool:
        with self.db:
            existing = self.db.execute(
                "SELECT id, note FROM reply_feedback WHERE reply_timestamp = ? AND positive = ? "
                "ORDER BY id DESC LIMIT 1",
                (timestamp, positive),
            ).fetchone()
            if existing is not None:
                if reaction or not note:
                    return False
                if not existing["note"]:
                    self.db.execute(
                        "UPDATE reply_feedback SET rated_at = ?, owner_request = ?, note = ?, reaction = 0 "
                        "WHERE id = ?",
                        (now, request, note, existing["id"]),
                    )
                    return True
            return bool(self.db.execute(
                "INSERT OR IGNORE INTO reply_feedback (reply_timestamp, rated_at, positive, owner_request, note, reaction)"
                " VALUES (?, ?, ?, ?, ?, ?)", (timestamp, now, positive, request, note, reaction),
            ).rowcount)

    def reply_feedback_counts(self, since: float, now: float) -> tuple[int, int]:
        row = self._rows(
            "SELECT COUNT(DISTINCT CASE WHEN positive THEN reply_timestamp END),"
            " COUNT(DISTINCT CASE WHEN NOT positive THEN reply_timestamp END)"
            " FROM reply_feedback WHERE rated_at BETWEEN ? AND ?", since, now,
        )[0]
        return row[0], row[1]

    def recent_negative_feedback(self):
        return self._rows("SELECT owner_request, note FROM reply_feedback WHERE NOT positive"
                          " ORDER BY rated_at DESC, id DESC LIMIT 5")

    def owner_lessons(self, limit: int = -1):
        return self._rows("SELECT id, note FROM reply_feedback WHERE note <> '' ORDER BY id DESC LIMIT ?", limit)

    def forget_owner_lesson(self, number: int) -> bool:
        return bool(self._write("UPDATE reply_feedback SET note = '' WHERE id = ? AND note <> ''", number).rowcount)

    async def remember_fact(self, fact: str) -> str:
        if not fact.strip():
            return "A fact must contain text."
        self._write("INSERT OR IGNORE INTO facts VALUES (?)", fact.strip())
        return "Fact remembered."

    async def forget_fact(self, fact: str) -> str:
        deleted = self._write("DELETE FROM facts WHERE fact = ?", fact.strip()).rowcount
        return "Fact forgotten." if deleted else "No matching fact."

    async def list_facts(self) -> str:
        return "\n".join(self.facts()) or "No saved facts."

    async def add_todo(self, text: str, due: str | None = None, category: str | None = None,
                       *, tainted: bool = False) -> str:
        text = text.strip()
        if not text:
            return "A todo must contain text."
        timestamp = local_datetime(due, self.tz, time(23, 59, 59)).timestamp() if due else None
        if category not in ("urgent", "later"):
            soon = timestamp is not None and timestamp < datetime.now(timezone.utc).timestamp() + 86400
            category = "urgent" if soon else "later"
        cursor = self._write("INSERT INTO todos (text, due, category, tainted) VALUES (?, ?, ?, ?)",
                             text, timestamp, category, tainted)
        return f"Added todo #{cursor.lastrowid} to {'Urgent' if category == 'urgent' else 'Longer term'}."

    async def complete_todo(self, todos: list[str], *, tainted: bool = False) -> str:
        return self._close_todos(todos, "Completed", "done = 1", tainted)

    async def remove_todo(self, todos: list[str], *, tainted: bool = False) -> str:
        # Keep the ID reserved because saved todo and check-in lists can still refer to it.
        return self._close_todos(todos, "Removed", "done = 2, focus_day = NULL, focus_rank = NULL", tainted)

    def _close_todos(self, todos: list[str], outcome: str, assignments: str, tainted: bool) -> str:
        if not isinstance(todos, list) or not todos:
            return "Provide an array of todo references. Nothing was changed."
        rows = self.todos()
        shown = self.numbered_list("todos")
        matched = {}
        errors = []
        # Resolve every entry against the same open list before changing any rows.
        for todo in todos:
            row, error = self._match_open_todo(todo, rows, shown)
            if row is None:
                errors.append(error)
            else:
                matched[row["id"]] = row
        sql = f"UPDATE todos SET {assignments}, tainted = tainted OR ? WHERE id = ? AND done = 0"
        with self.db:
            changed = [row for todo_id, row in matched.items() if self.db.execute(sql, (tainted, todo_id)).rowcount]
        if changed:
            errors.insert(0, f"{outcome}: {', '.join(row['text'] for row in changed)}.")
        result = "\n".join(errors) or "No matching open todos. Nothing was changed."
        return UntrustedTodoResult(result) if any(row["tainted"] for row in changed) else result

    async def move_todo(self, todo: str, category: str, *, tainted: bool = False) -> str:
        if category not in ("urgent", "later"):
            raise ValueError("Use a category of urgent or later")
        row, error = self._match_open_todo(todo, self.todos(), self.numbered_list("todos"))
        if row is None:
            return error
        # Longer term means out of any top 3, as the check-in's "later" does.
        changed = self._write("UPDATE todos SET category = ?, focus_day = CASE WHEN ? = 'later' THEN NULL "
                              "ELSE focus_day END, tainted = tainted OR ? WHERE id = ? AND done = 0",
                              category, category, tainted, row["id"]).rowcount
        label = "Urgent" if category == "urgent" else "Longer term"
        if not changed:
            return f"No open todo matches {todo!r}. Nothing was changed."
        result = f"Moved {row['text']} to {label}."
        return UntrustedTodoResult(result) if row["tainted"] else result

    def todos(self, due_before: float | None = None):
        if due_before is not None:
            return self._rows("SELECT * FROM todos WHERE done = 0 AND due < ? ORDER BY due, id", due_before)
        return self._rows("SELECT * FROM todos WHERE done = 0 ORDER BY due IS NULL, due, id")

    def _todo_due(self, row: sqlite3.Row) -> str:
        return f" (due {datetime.fromtimestamp(row['due'], self.tz):%Y-%m-%d %H:%M})" if row["due"] is not None else ""

    def todo_line(self, row: sqlite3.Row) -> str:
        return f"{row['text']}{self._todo_due(row)}"

    def focus(self, day: str):
        """The open todos picked as that day's top 3, in the owner's order."""
        return self._rows("SELECT * FROM todos WHERE done = 0 AND focus_day = ? ORDER BY focus_rank, id", day)

    def _resolve_todo_ref(self, entry: str, shown: dict, by_text: dict[str, int], *,
                          sections: str = "ul") -> int | None:
        token = entry.strip()
        match = re.fullmatch(rf"#?([{sections}])(\d+)", token, re.IGNORECASE)
        if match:
            ids = shown.get(match[1].lower(), []) if isinstance(shown, dict) else []
            index = int(match[2])
            return ids[index - 1] if 1 <= index <= len(ids) else None
        number = token.removeprefix("#")
        return int(number) if number.isdecimal() else by_text.get(token.casefold())

    def _match_open_todo(self, todo: str, rows: list[sqlite3.Row], shown: list | dict):
        if not isinstance(todo, str) or re.fullmatch(r"#?\d+", todo.strip()):
            return None, f"Use a section reference or todo text for {todo!r}. Nothing was changed."
        if re.fullmatch(r"#?[ulf]\d+", todo.strip(), re.IGNORECASE):
            todo_id = self._resolve_todo_ref(todo, shown, {}, sections="ulf")
            matches = [row for row in rows if row["id"] == todo_id]
        else:
            def normalize(text: str) -> str:
                return "".join(char for char in text.casefold() if char.isalnum())

            query = normalize(todo)
            candidates = [(normalize(row["text"]), row) for row in rows] if query else []
            matches = ([row for text, row in candidates if query == text]
                       or [row for text, row in candidates if query in text])
        if len(matches) == 1:
            return matches[0], ""
        if matches:
            return None, f"More than one open todo matches {todo!r}. Nothing was changed."
        return None, f"No open todo matches {todo!r}. Nothing was changed."

    def set_focus(self, day: str, entries: list[str], replace: bool = False, *,
                  missing: list[str] | None = None) -> list[sqlite3.Row]:
        """Make each entry one of the day's top 3. "u2"/"l3" (from the last shown todo list), "#4", "4",
        or a todo's exact text picks an existing todo; anything else becomes a new Urgent todo."""
        with self.db:
            # The owner's new picks come first; carried-over items fill any remaining slots and
            # otherwise stay on the todo list.
            carried = [] if replace else [row["id"] for row in self.focus(day)]
            self.db.execute("UPDATE todos SET focus_day = NULL, focus_rank = NULL WHERE focus_day = ?", (day,))
            open_todos = self.todos()
            by_id = {row["id"]: row for row in open_todos}
            by_text = {row["text"].strip().casefold(): row["id"] for row in open_todos}
            shown = self.numbered_list("todos")
            picked: list[int] = []
            for entry in entries:
                if len(picked) >= self.FOCUS_LIMIT:
                    break
                todo_id = self._resolve_todo_ref(entry, shown, by_text)
                if (re.fullmatch(r"#?[ul]\d+", entry.strip(), re.IGNORECASE)
                        and (todo_id is None or todo_id not in by_id)):
                    token = entry.strip()
                    if missing is not None and token not in missing:
                        missing.append(token)
                    continue  # A u/l pick not in its section; don't turn "u9" into a todo.
                if todo_id in picked:
                    continue
                if todo_id not in by_id:
                    todo_id = self.db.execute("INSERT INTO todos (text, category) VALUES (?, 'urgent')",
                                              (entry,)).lastrowid
                    by_text[entry.casefold()] = todo_id
                picked.append(todo_id)
            picked += [todo_id for todo_id in carried if todo_id not in picked][:self.FOCUS_LIMIT - len(picked)]
            for rank, todo_id in enumerate(picked, 1):
                self.db.execute("UPDATE todos SET focus_day = ?, focus_rank = ? WHERE id = ?", (day, rank, todo_id))
            return self.focus(day)

    def resolve_focus(self, todo_id: int, outcome: str, tomorrow: str) -> bool:
        """Close out one of the day's top 3: done, carried to tomorrow, or moved to longer term."""
        sql = {"done": "UPDATE todos SET done = 1, focus_day = NULL WHERE id = ? AND done = 0",
               "tomorrow": "UPDATE todos SET focus_day = ?, focus_rank = 0 WHERE id = ? AND done = 0 "
                           "AND focus_day IS NOT NULL AND focus_day IS NOT ? "
                           "AND (SELECT COUNT(*) FROM todos WHERE done = 0 AND focus_day = ?) < ?",
               "later": "UPDATE todos SET category = 'later', focus_day = NULL "
                        "WHERE id = ? AND done = 0 AND focus_day IS NOT NULL"}[outcome]
        args = (tomorrow, todo_id, tomorrow, tomorrow, self.FOCUS_LIMIT) if outcome == "tomorrow" else (todo_id,)
        return bool(self._write(sql, *args).rowcount)

    def todos_text(self, day: str, *, show_refs: bool = False) -> str:
        focus_rows = self.focus(day)
        focus_ids = {row["id"] for row in focus_rows}
        open_todos = [row for row in self.todos() if row["id"] not in focus_ids]
        urgent_rows = [row for row in open_todos if row["category"] == "urgent"]
        later_rows = [row for row in open_todos if row["category"] == "later"]
        self.save_numbered_list("todos", {
            "f": [row["id"] for row in focus_rows],
            "u": [row["id"] for row in urgent_rows],
            "l": [row["id"] for row in later_rows],
        })
        sections = []
        for ref, label, rows in (("f", "🎯 Today's focus", focus_rows), ("u", "🔴 Urgent", urgent_rows),
                                 ("l", "🗂 Longer term", later_rows)):
            if rows:
                prefix = ref if show_refs else ""
                lines = [f"{prefix}{index}. {self.todo_line(row)}" for index, row in enumerate(rows, 1)]
                sections.append(label + "\n" + "\n".join(lines))
        if not sections:
            return "No open todos."
        result = "\n\n".join(sections) + "\n\nPick for /top3 with u1 or l2."
        return UntrustedTodoResult(result) if any(row["tainted"] for row in focus_rows + urgent_rows + later_rows) else result

    async def list_todos(self) -> str:
        return self.todos_text(datetime.now(self.tz).date().isoformat(), show_refs=True)

    async def set_reminder(self, text: str, when: str) -> str:
        if len(when) <= 10:
            return "Specify a date and time for the reminder."
        # Round-trip through UTC so a wall time skipped by a DST change is confirmed as the time it fires.
        due = local_datetime(when, self.tz).astimezone(timezone.utc).astimezone(self.tz)
        self._write("INSERT INTO reminders (text, due) VALUES (?, ?)", text, due.timestamp())
        return f"Reminder set for {due.astimezone(self.tz):%Y-%m-%d %H:%M %Z}."

    def due_reminders(self, now: float):
        return self._rows("SELECT * FROM reminders WHERE sent = 0 AND due <= ? ORDER BY due, id", now)

    def reminder_sent(self, reminder_id: int):
        self._write("UPDATE reminders SET sent = 1 WHERE id = ?", reminder_id)

    def history(self) -> list[dict[str, str]]:
        rows = self._rows("SELECT user, assistant FROM chat ORDER BY id")
        return [{"role": role, "content": row[role]} for row in rows for role in ("user", "assistant")]

    def save_turn(self, user: str, assistant: str):
        with self.db:
            self.db.execute("INSERT INTO chat (user, assistant) VALUES (?, ?)", (user, assistant))
            self.db.execute("DELETE FROM chat WHERE id IN (SELECT id FROM chat ORDER BY id DESC LIMIT -1 OFFSET ?)",
                            (self.history_turns,))

    def stage(self, tool: str, arguments: dict) -> str:
        action_id = uuid4().hex
        now = datetime.now(timezone.utc).timestamp()
        with self.db:
            self.db.execute("DELETE FROM pending WHERE created_at <= ?", (now - self.ACTION_TTL,))
            self.db.execute("DELETE FROM signal_approvals WHERE action_id NOT IN (SELECT id FROM pending)")
            self.db.execute("INSERT INTO pending (id, tool, arguments, created_at) VALUES (?, ?, ?, ?)",
                            (action_id, tool, json.dumps(arguments), now))
        return action_id

    def take_action(self, action_id: str) -> tuple[str, dict] | None:
        with self.db:
            row = self.db.execute(
                "DELETE FROM pending WHERE id = ? RETURNING tool, arguments, created_at", (action_id,)
            ).fetchone()
        if row is None or row["created_at"] <= datetime.now(timezone.utc).timestamp() - self.ACTION_TTL:
            return None
        return row["tool"], json.loads(row["arguments"])

    def pending_mail_action(self, action_id: str) -> tuple[str, dict] | None:
        rows = self._rows(
            "SELECT tool, arguments FROM pending WHERE id = ? AND tool IN ('mark_read', 'move_email')", action_id,
        )
        if rows:
            return rows[0]["tool"], json.loads(rows[0]["arguments"])
        return None

    def signal_approval_number(self, action_id: str) -> int:
        with self.db:
            return self.db.execute(
                "INSERT INTO signal_approvals (action_id) VALUES (?) "
                "ON CONFLICT (action_id) DO UPDATE SET action_id = excluded.action_id RETURNING number", (action_id,)
            ).fetchone()["number"]

    def signal_approvals(self) -> dict[int, str]:
        since = datetime.now(timezone.utc).timestamp() - self.ACTION_TTL
        return {row["number"]: row["action_id"] for row in self._rows(
            "SELECT number, action_id FROM signal_approvals JOIN pending ON pending.id = action_id "
            "WHERE created_at > ? ORDER BY number", since
        )}

    def seen(self, connector: str, item_id: str) -> bool:
        return bool(self._rows("SELECT 1 FROM triage WHERE source = ? AND item_id = ?", connector, item_id))

    def stage_items(self, connector: str, items: list[Item], now: float):
        """Durably persist unseen polled items before advancing the connector cursor."""
        if not items:
            return
        with self.db:
            for item in items:
                if self.db.execute(
                    "SELECT 1 FROM triage WHERE source = ? AND item_id = ?", (connector, item.id)
                ).fetchone():
                    continue
                self.db.execute(
                    """
                    INSERT OR IGNORE INTO pending_items
                    (source, item_id, title, body, meta, attempts, created_at)
                    VALUES (?, ?, ?, ?, ?, 0, ?)
                    """,
                    (connector, item.id, item.title, item.body, json.dumps(item.meta, ensure_ascii=False), now),
                )

    def pending_items(self, connector: str) -> list[tuple[Item, int]]:
        rows = self._rows(
            "SELECT item_id, title, body, meta, attempts FROM pending_items "
            "WHERE source = ? ORDER BY created_at, rowid",
            connector,
        )
        return [
            (Item(connector, row["item_id"], row["title"], row["body"], json.loads(row["meta"])), row["attempts"])
            for row in rows
        ]

    def note_pending_attempt(self, connector: str, item_id: str) -> int:
        with self.db:
            row = self.db.execute(
                "UPDATE pending_items SET attempts = attempts + 1 "
                "WHERE source = ? AND item_id = ? RETURNING attempts",
                (connector, item_id),
            ).fetchone()
        return row["attempts"] if row is not None else 0

    def clear_pending_item(self, connector: str, item_id: str):
        self._write("DELETE FROM pending_items WHERE source = ? AND item_id = ?", connector, item_id)

    def register_mail_sources(self, sources) -> None:
        self.mail_sources.update(source for source in sources if source)

    def _source_clause(self, source: str | tuple[str, ...] | set[str],
                       column: str = "source") -> tuple[str, tuple[str, ...]]:
        sources = (source,) if isinstance(source, str) else tuple(sorted(source) if isinstance(source, set) else source)
        if not sources:
            return "1 = 0", ()
        placeholders = ", ".join("?" for _ in sources)
        return f"{column} IN ({placeholders})", sources

    def _mail_source_clause(self) -> tuple[str, tuple[str, ...]]:
        return self._source_clause(self.mail_sources)

    def record_triage(self, connector: str, item: Item, result, now: float,
                      event_start: float | None, all_day: bool, sender: str = "", unsubscribe: str = "",
                      sent: float | None = None, triage_failed: bool = False, *, file_ref: str | None = None,
                      model_category: str | None = None, ignored: bool = False) -> bool:
        # Explicitly labelled urgent mail may be surfaced in /inbox under a different triage category.
        body_digest = None
        is_mail = connector in self.mail_sources and event_start is None
        if is_mail and not ignored and (result.category == "urgent" or _URGENT_BODY_PREFIX.match(item.body.lstrip())):
            body_digest = mail_body_digest(item.body)
        subject = mail_subject(item) if is_mail else ""
        if not triage_failed and not ignored and model_category is None:
            model_category = result.category
        with self.db:
            cursor = self.db.execute("""
                INSERT OR IGNORE INTO triage
                (source, item_id, title, category, summary, suggested_action, observed, event_start, all_day, sender,
                 unsubscribe, sent, triage_failed, file_ref, mail_body_digest, model_category, mail_subject, ignored)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (connector, item.id, item.title, result.category, result.summary, result.suggested_action,
                  now, event_start, all_day, sender, unsubscribe, sent, int(triage_failed), file_ref, body_digest,
                  model_category, subject, ignored))
            self.db.execute("DELETE FROM pending_items WHERE source = ? AND item_id = ?", (connector, item.id))
            return bool(cursor.rowcount)

    def triage_row(self, source: str, item_id: str):
        rows = self._rows("SELECT * FROM triage WHERE source = ? AND item_id = ?", source, item_id)
        return rows[0] if rows else None

    def record_correction(self, source: str, item_id: str, action: str, now: float | None = None):
        """Record an explicit owner action, once per item and action type."""
        if source not in self.mail_sources:
            return
        row = self.triage_row(source, item_id)
        if row is None or row["event_start"] is not None:
            return
        sender, domain = sender_identity(row["sender"])
        category = row["model_category"]
        label = corrected_label(action, category)
        timestamp = datetime.now(timezone.utc).timestamp() if now is None else now
        learned = False
        with self.db:
            self.db.execute("""
                INSERT OR REPLACE INTO triage_corrections
                (source, item_id, model_category, owner_action, corrected_label, sender, sender_domain, subject, corrected_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (source, item_id, category, action, label, sender, domain, row["mail_subject"], timestamp))
            if sender and action in {"low", "ignore"} and is_override(category, label):
                learned = self._learn_low_rule(sender)
        if learned:
            log.info("Automatically learned low sender rules: %d", 1)

    def _learn_low_rule(self, sender: str) -> bool:
        # Runs in the correction transaction so another writer cannot add a keep rule between check and insert.
        if self.sender_rule(sender):
            return False
        count, kept = self.db.execute("""
            SELECT
                (SELECT COUNT(*) FROM (
                    SELECT source, item_id FROM triage_corrections
                    WHERE sender = ? AND owner_action IN ('low', 'ignore')
                        AND model_category IN ('urgent', 'needs_reply', 'fyi')
                    GROUP BY source, item_id
                )),
                EXISTS (SELECT 1 FROM triage_corrections WHERE sender = ? AND corrected_label = 'keep')
        """, (sender, sender)).fetchone()
        if kept or count < self.LOW_CORRECTIONS_BEFORE_RULE:
            return False
        return bool(self.db.execute("""
            INSERT INTO senders (pattern, rule, learned_low) VALUES (?, 'low', 1)
            ON CONFLICT (pattern) DO UPDATE SET rule = excluded.rule, learned_low = 1 WHERE senders.rule = ''
        """, (sender,)).rowcount)

    def latest_labeled_corrections(self):
        return self._rows("""
            SELECT source, item_id, model_category, corrected_label, sender, sender_domain, subject, corrected_at
            FROM (
                SELECT *, ROW_NUMBER() OVER (
                    PARTITION BY source, item_id ORDER BY corrected_at DESC, rowid DESC
                ) AS latest
                FROM triage_corrections WHERE corrected_label IS NOT NULL
            )
            WHERE latest = 1 AND model_category IS NOT NULL
            ORDER BY corrected_at DESC, source, item_id
        """)

    def accuracy_rows(self, since: float, now: float):
        clause, sources = self._source_clause(self.mail_sources, "t.source")
        if not sources:
            return []
        return self._rows(f"""
            SELECT t.observed, t.model_category, c.corrected_label, c.sender_domain
            FROM triage t
            LEFT JOIN triage_corrections c ON c.rowid = (
                SELECT rowid FROM triage_corrections
                WHERE source = t.source AND item_id = t.item_id AND corrected_label IS NOT NULL
                    AND corrected_at <= ?
                ORDER BY corrected_at DESC, rowid DESC LIMIT 1
            )
            WHERE {clause} AND t.event_start IS NULL AND t.triage_failed = 0
                AND t.model_category IS NOT NULL AND t.observed >= ? AND t.observed <= ?
        """, now, *sources, since, now)

    def ignore(self, source: str | tuple[str, ...], item_id: str) -> bool:
        """Hide an item from pushes, briefs, and inbox lists. The mailbox is untouched."""
        clause, sources = self._source_clause(source)
        if not sources:
            return False
        return bool(self._write(
            f"UPDATE triage SET ignored = 1 WHERE {clause} AND item_id = ?",
            *sources, item_id,
        ).rowcount)

    def bury_sender(self, sender: str) -> int:
        """Mark every email already triaged from this sender low and ignored."""
        clause, sources = self._mail_source_clause()
        return self._write(
            f"UPDATE triage SET category = 'low', ignored = 1, file_ref = NULL WHERE {clause} "
            "AND lower(sender) = lower(?) AND (ignored = 0 OR category != 'low' OR file_ref IS NOT NULL)",
            *sources, sender.strip(),
        ).rowcount

    def sender_previously_ignored(self, sender: str) -> bool:
        clause, sources = self._mail_source_clause()
        return bool(self._rows(
            f"SELECT 1 FROM triage WHERE ignored = 1 AND {clause} "
            "AND lower(sender) = lower(?) LIMIT 1", *sources, sender,
        ))

    async def ignore_email(self, item_id: str) -> str:
        if not self.ignore(tuple(sorted(self.mail_sources)), item_id):
            return f"No tracked email with ID {item_id}."
        return "Ignored. Hausvogt will not mention that email again."

    def mark_filed(self, source: str, item_id: str):
        self._write("UPDATE triage SET filed = 1, file_ref = NULL WHERE source = ? AND item_id = ?", source, item_id)

    def pending_filings(self, source: str) -> list[str]:
        return [row["item_id"] for row in self._rows(
            "SELECT item_id FROM triage WHERE source = ? AND file_ref IS NOT NULL", source,
        )]

    def clear_pending_filing(self, source: str, item_id: str):
        self._write("UPDATE triage SET file_ref = NULL WHERE source = ? AND item_id = ?", source, item_id)

    def note_filing_failure(self, source: str, item_id: str, max_failures: int):
        self._write("""
            UPDATE triage
            SET file_failures = file_failures + 1,
                file_ref = CASE WHEN file_failures + 1 >= ? THEN NULL ELSE file_ref END
            WHERE source = ? AND item_id = ?
        """, max_failures, source, item_id)

    def note_marked_read(self, source: str, item_id: str):
        self._write("UPDATE triage SET marked_read = 1 WHERE source = ? AND item_id = ?", source, item_id)

    def low_senders(self, since: float):
        return self._rows("""
            SELECT sender, COUNT(*) AS count, MAX(unsubscribe) AS unsubscribe FROM triage
            WHERE category = 'low' AND source = 'email' AND sender != '' AND observed >= ?
            GROUP BY sender ORDER BY count DESC, sender
        """, since)

    def unsubscribe_senders(self, since: float, limit: int | None = 15):
        """Low-priority senders for the weekly unsubscribe list, prioritizing mailto-only senders."""
        rows = [row for row in self.low_senders(since)
                if sender_identity(row["sender"])[0] and self.sender_rule(row["sender"]) != "keep"]
        rows.sort(key=lambda row: not row["unsubscribe"].lower().startswith("mailto:"))
        return rows if limit is None else rows[:limit]

    def unsubscribe_drafted(self, sender: str) -> bool:
        address = sender.strip().lower()
        return bool(address and self._rows("SELECT 1 FROM unsubscribe_drafts WHERE sender = ?", address))

    def mark_unsubscribe_drafted(self, sender: str, now: float | None = None):
        address = sender.strip().lower()
        if address:
            timestamp = datetime.now(timezone.utc).timestamp() if now is None else now
            self._write("INSERT OR REPLACE INTO unsubscribe_drafts (sender, drafted_at) VALUES (?, ?)",
                        address, timestamp)

    def set_unsubscribe(self, sender: str, link: str):
        self._write("UPDATE triage SET unsubscribe = ? WHERE sender = ? AND unsubscribe = ''", link, sender)

    def save_unsubscribe_snapshot(self, senders: list[dict[str, str]], now: float | None = None) -> str:
        """Persist the displayed /unsubscribe senders and destinations for single-use button callbacks."""
        snapshot_id = uuid4().hex
        created_at = datetime.now(timezone.utc).timestamp() if now is None else now
        with self.db:
            self.db.execute("DELETE FROM unsubscribe_snapshots WHERE created_at <= ?",
                            (created_at - self.UNSUBSCRIBE_TTL,))
            self.db.execute(
                "INSERT INTO unsubscribe_snapshots (id, created_at, senders) VALUES (?, ?, ?)",
                (snapshot_id, created_at, json.dumps(senders)),
            )
        return snapshot_id

    def take_unsubscribe_snapshot(self, snapshot_id: str, kind: str,
                                  now: float | None = None) -> tuple[str, list[dict[str, str]]]:
        """Claim one single-use action ('draft' or 'file') on an unexpired unsubscribe snapshot."""
        column = {"draft": "drafted", "file": "filed"}[kind]
        current = datetime.now(timezone.utc).timestamp() if now is None else now
        with self.db:
            self.db.execute("DELETE FROM unsubscribe_snapshots WHERE created_at <= ?",
                            (current - self.UNSUBSCRIBE_TTL,))
            row = self.db.execute(
                f"SELECT senders, {column} FROM unsubscribe_snapshots WHERE id = ?", (snapshot_id,)
            ).fetchone()
            if row is None:
                return "expired", []
            if row[column]:
                return "done", []
            updated = self.db.execute(
                f"UPDATE unsubscribe_snapshots SET {column} = 1 WHERE id = ? AND {column} = 0", (snapshot_id,)
            ).rowcount
            if not updated:
                return "done", []
        return "ok", json.loads(row["senders"])

    def release_unsubscribe_snapshot(self, snapshot_id: str, kind: str):
        """Release a claimed unsubscribe snapshot action so the owner can retry after an error."""
        column = {"draft": "drafted", "file": "filed"}[kind]
        self._write(f"UPDATE unsubscribe_snapshots SET {column} = 0 WHERE id = ?", snapshot_id)

    def sender_rule(self, sender: str) -> str:
        """'keep', 'low', or '' for an address. A domain keep also protects against a learned low."""
        address, domain = sender_identity(sender)
        if not address:
            return ""
        rows = {row["pattern"]: row for row in self._rows(
            "SELECT pattern, rule, learned_low FROM senders WHERE pattern IN (?, ?) AND rule != ''", address, domain)}
        exact, domain_row = rows.get(address), rows.get(domain)
        domain_rule = domain_row["rule"] if domain_row else ""
        if exact and (not exact["learned_low"] or domain_rule != "keep"):
            return exact["rule"]
        return domain_rule

    def note_archive(self, sender: str) -> bool:
        """Count an owner archive; return True when the sender just became low priority."""
        address, _ = sender_identity(sender)
        if not address or self.sender_rule(address) == "keep":
            return False
        self._write("""INSERT INTO senders (pattern, archives) VALUES (?, 1)
                       ON CONFLICT (pattern) DO UPDATE SET archives = archives + 1""", address)
        archives = self._rows("SELECT archives FROM senders WHERE pattern = ?", address)[0][0]
        if archives >= self.ARCHIVES_BEFORE_LOW and self.sender_rule(address) != "low":
            self._write("UPDATE senders SET rule = 'low' WHERE pattern = ?", address)
            return True
        return False

    async def set_sender_rule(self, sender: str, rule: str) -> str:
        pattern = sender.strip().lower().removeprefix("@")
        if rule not in ("keep", "low", "none") or not pattern or " " in pattern or "." not in pattern:
            raise ValueError("Use an email address or domain and a rule of keep, low, or none")
        self._write("""INSERT INTO senders (pattern, rule) VALUES (?, ?)
                       ON CONFLICT (pattern) DO UPDATE SET rule = excluded.rule, archives = 0, learned_low = 0""",
                    pattern, "" if rule == "none" else rule)
        return {"keep": f"Mail from {pattern} will always be shown and never filed.",
                "low": f"Mail from {pattern} will be filed as low priority.",
                "none": f"Cleared the rule for {pattern}."}[rule]

    def unpushed_urgent(self):
        return self._rows("SELECT * FROM triage WHERE category = 'urgent' AND pushed = 0 AND ignored = 0 ORDER BY observed")

    def count_urgent_pushes_since(self, since: float) -> int:
        return self._rows("SELECT COUNT(*) FROM triage WHERE pushed_at > ?", since)[0][0]

    def mark_pushed(self, source: str, item_id: str, timestamp: float):
        self._write("UPDATE triage SET pushed = 1, pushed_at = ? WHERE source = ? AND item_id = ?",
                    timestamp, source, item_id)

    def defer_urgent(self):
        self._write("UPDATE triage SET pushed = 2 WHERE category = 'urgent' AND pushed = 0")

    def deferred_urgent(self):
        return self._rows("SELECT * FROM triage WHERE pushed = 2 AND ignored = 0 ORDER BY observed")

    def mark_deferred_briefed(self, rows):
        with self.db:
            self.db.executemany("UPDATE triage SET pushed = 1 WHERE source = ? AND item_id = ? AND pushed = 2",
                                [(row["source"], row["item_id"]) for row in rows])

    def inbox(self, since: float, *, actionable: bool = False, source: str | tuple[str, ...] | None = None,
              fyi_since: float | None = None):
        # Skip ignored mail, and mail sent well before the window that was triaged late.
        query = ("SELECT * FROM triage WHERE event_start IS NULL AND ignored = 0 AND observed >= ?"
                 " AND (sent IS NULL OR sent >= ?)")
        args = [since, since - 86400]
        if source is not None:
            clause, sources = self._source_clause(source)
            if not sources:
                return []
            query += f" AND {clause}"
            args.extend(sources)
        if fyi_since is not None:
            query += " AND (category != 'fyi' OR COALESCE(sent, observed) >= ?)"
            args.append(fyi_since)
        if actionable:
            query += " AND category IN ('urgent', 'needs_reply') ORDER BY CASE category WHEN 'urgent' THEN 0 ELSE 1 END,"
        else:
            query += " ORDER BY"
        return self._rows(query + " observed DESC", *args)

    def events(self, start: float, end: float):
        return self._rows("SELECT * FROM triage WHERE event_start >= ? AND event_start < ? ORDER BY event_start", start, end)

    def noticed(self, notice_id: str) -> bool:
        return bool(self._rows("SELECT 1 FROM notices WHERE id = ?", notice_id))

    def mark_notice(self, notice_id: str):
        self._write("INSERT OR IGNORE INTO notices VALUES (?)", notice_id)

    def save_numbered_list(self, name: str, snapshot: list | dict):
        self._write("INSERT OR REPLACE INTO numbered_lists VALUES (?, ?)", name, json.dumps(snapshot))

    def numbered_list(self, name: str) -> list | dict:
        rows = self._rows("SELECT snapshot FROM numbered_lists WHERE name = ?", name)
        return json.loads(rows[0]["snapshot"]) if rows else []

    def tools(self) -> list[Tool]:
        text = {"type": "string"}
        todo_ref = "Use a reference from the last todo list (u1 for Urgent, l1 for Longer term, f1 for Today's focus) or the todo's text."

        def tool(fn, description, required=(), **properties):
            return Tool(fn.__name__, description, {
                "type": "object", "properties": properties, "required": list(required),
            }, fn)

        return [
            tool(self.remember_fact, "Save a fact explicitly shared by the owner.", ("fact",), fact=text),
            tool(self.forget_fact, "Forget a saved fact by exact text.", ("fact",), fact=text),
            tool(self.list_facts, "List saved facts about the owner."),
            tool(self.add_todo, "Add a todo. Optional due date or datetime in ISO 8601, local unless offset given. "
                 "Optional category: urgent (needs doing soon) or later (longer term). Defaults by due date.",
                 ("text",), text=text, due=text, category={"type": "string", "enum": ["urgent", "later"]}),
            tool(self.move_todo, "Move an open todo to the urgent or later (longer term) list. " + todo_ref,
                 ("todo", "category"), todo=text,
                 category={"type": "string", "enum": ["urgent", "later"]}),
            tool(self.complete_todo, "Mark one or more open todos complete. " + todo_ref,
                 ("todos",), todos={"type": "array", "items": text, "minItems": 1}),
            tool(self.remove_todo, "Delete one or more open todos the owner no longer wants. "
                 "Use complete_todo when the owner did the todo. " + todo_ref,
                 ("todos",), todos={"type": "array", "items": text, "minItems": 1}),
            tool(self.list_todos, "List open todos and their due dates. Present the list to the owner as given, "
                 "keeping its sections and numbers."),
            tool(self.set_reminder, "Set a reminder for an ISO 8601 datetime, local unless offset given.",
                 ("text", "when"), text=text, when=text),
            tool(self.ignore_email, "Stop mentioning a triaged email in pushes, briefs, and inbox lists. "
                 "Use the item ID from inbox_priorities. The email stays in the mailbox.",
                 ("item_id",), item_id=text),
            tool(self.set_sender_rule, "Set how the owner's mail from an address or whole domain is handled: "
                 "keep (always show, never file), low (file into the Hausvogt Low folder), or none (clear).",
                 ("sender", "rule"), sender=text, rule={"type": "string", "enum": ["keep", "low", "none"]}),
        ]
