"""Obsidian vault: plain Markdown notes Hausvogt searches, reads, and writes.

The vault syncs with the owner's devices through Syncthing, so its content is untrusted like email:
reading a note taints the turn. Synced symlinks are never followed; every path is opened one
directory at a time with O_NOFOLLOW. Hausvogt writes only under Hausvogt/ and appends to Daily/.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import sqlite3
import stat
import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import httpx

from ..llm import clip, is_invisible
from .base import Connector, Tool, tool_schema

log = logging.getLogger(__name__)

MAX_NOTE_BYTES = 256 * 1024
MAX_READ_CHARS = 6000
CHUNK_CHARS = 800
EMBED_BATCH = 32
OWN_FOLDER = "Hausvogt"
DAILY_FOLDER = "Daily"
_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def note_parts(path: str, *, literal: bool = False) -> list[str]:
    """Split a vault-relative note path. Hidden names (.obsidian, .stversions) and '..' are refused."""
    if not literal:
        path = path.replace("\\", "/")
    parts = [part for part in path.split("/") if part not in ("", ".")]
    if not parts or any(part.startswith(".") for part in parts) or not parts[-1].endswith(".md"):
        raise ValueError("Use a vault-relative path to a .md note, such as Projects/Thesis.md")
    return parts


def _text(raw: bytes) -> str:
    return "".join(char for char in raw.decode("utf-8", "replace") if not is_invisible(char) or char in "\n\t")


def _chunks(body: str) -> list[str]:
    chunks = []
    for section in re.split(r"(?m)(?=^#{1,6}[ \t])", body):
        chunk = ""
        for paragraph in re.split(r"\n[ \t]*\n", section.strip()):
            if not paragraph:
                continue
            if chunk and len(chunk) + len(paragraph) + 2 > CHUNK_CHARS:
                chunks.append(chunk)
                chunk = ""
            while len(paragraph) > CHUNK_CHARS:
                end = paragraph.rfind(" ", CHUNK_CHARS // 2, CHUNK_CHARS + 1)
                end = end if end != -1 else CHUNK_CHARS
                chunks.append(paragraph[:end])
                paragraph = paragraph[end:].lstrip()
            chunk = f"{chunk}\n\n{paragraph}" if chunk else paragraph
        if chunk:
            chunks.append(chunk)
    return chunks


@dataclass(frozen=True)
class NoteMatch:
    path: str
    modified: str
    snippet: str = ""


class NotesConnector(Connector):
    name = "notes"

    @classmethod
    def skip_reason(cls, settings) -> str | None:
        return "skipped (NOTES_DIR unset)" if settings.notes_dir is None else None

    @classmethod
    def from_settings(cls, settings) -> "NotesConnector":
        return cls(
            settings.notes_dir,
            settings.data_dir,
            settings.tz,
            ollama_url=settings.ollama_url,
            embed_model=settings.embed_model,
            notes_folder=settings.notes_folder,
        )

    def __init__(self, vault: Path, state_dir: Path, tz, *, ollama_url: str = "", embed_model: str = "",
                 notes_folder: str = OWN_FOLDER):
        self.root = Path(vault)
        self.tz = tz
        self.notes_folder = notes_folder
        self._embed_url = f"{ollama_url.rstrip('/')}/api/embed"
        self._embed_model = embed_model if ollama_url else ""
        self._embed_warning = False
        self._lock = threading.Lock()
        self.db = sqlite3.connect(Path(state_dir) / "notes-index.sqlite3", check_same_thread=False)
        row = self.db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='notes'").fetchone()
        if row and "UNINDEXED" in (row[0] or ""):
            self.db.executescript("DROP TABLE notes; DELETE FROM files;")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS files (path TEXT PRIMARY KEY, mtime_ns INTEGER, size INTEGER);
            CREATE VIRTUAL TABLE IF NOT EXISTS notes USING fts5(path, body, tokenize='porter unicode61');
            CREATE TABLE IF NOT EXISTS note_embeddings (
                path TEXT, mtime_ns INTEGER, model TEXT, vectors TEXT NOT NULL,
                PRIMARY KEY (path, mtime_ns, model)
            );
        """)

    # Safe file access: no symlinks anywhere below the vault root.
    def _open_dir(self, parts: list[str], create: bool = False) -> int:
        fd = os.open(self.root, _DIR)
        try:
            for part in parts:
                if create:
                    try:
                        os.mkdir(part, 0o770, dir_fd=fd)
                    except FileExistsError:
                        pass
                child = os.open(part, _DIR, dir_fd=fd)
                os.close(fd)
                fd = child
            return fd
        except BaseException:
            os.close(fd)
            raise

    def _open_file(self, parts: list[str], flags: int, create: bool = False) -> int:
        parent = self._open_dir(parts[:-1], create)
        try:
            fd = os.open(parts[-1], flags | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, 0o660, dir_fd=parent)
        finally:
            os.close(parent)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            raise ValueError("Not a note")
        return fd

    def _read_bytes(self, parts: list[str]) -> bytes:
        with os.fdopen(self._open_file(parts, os.O_RDONLY), "rb") as handle:
            return handle.read(MAX_NOTE_BYTES)

    def _walk(self, fd: int, prefix: str, found: dict):
        with os.scandir(fd) as entries:
            for entry in entries:
                if entry.name.startswith("."):
                    continue
                if entry.is_dir(follow_symlinks=False):
                    child = os.open(entry.name, _DIR, dir_fd=fd)
                    try:
                        self._walk(child, f"{prefix}{entry.name}/", found)
                    finally:
                        os.close(child)
                elif entry.is_file(follow_symlinks=False) and entry.name.endswith(".md"):
                    info = entry.stat(follow_symlinks=False)
                    found[prefix + entry.name] = (info.st_mtime_ns, info.st_size)

    def _refresh(self):
        """Reindex notes whose size or modification time changed since the last look."""
        found = {}
        root = os.open(self.root, _DIR)
        try:
            self._walk(root, "", found)
        finally:
            os.close(root)
        known = {path: (mtime, size) for path, mtime, size in self.db.execute("SELECT path, mtime_ns, size FROM files")}
        with self.db:
            stale = [path for path in known if known[path] != found.get(path)]
            for path in stale:
                self.db.execute("DELETE FROM files WHERE path = ?", (path,))
                self.db.execute("DELETE FROM notes WHERE path = ?", (path,))
                self.db.execute("DELETE FROM note_embeddings WHERE path = ?", (path,))
            for path, signature in found.items():
                if known.get(path) == signature:
                    continue
                try:
                    body = _text(self._read_bytes(path.split("/")))
                except (OSError, ValueError):
                    continue
                self.db.execute("INSERT INTO notes (path, body) VALUES (?, ?)", (path, body))
                self.db.execute("INSERT INTO files VALUES (?, ?, ?)", (path, *signature))

    def _date(self, mtime_ns: int) -> str:
        return f"{datetime.fromtimestamp(mtime_ns / 1e9, self.tz):%Y-%m-%d}"

    def _modified(self, path: str) -> str:
        row = self.db.execute("SELECT mtime_ns FROM files WHERE path = ?", (path,)).fetchone()
        return self._date(row[0]) if row else ""

    def _recent(self, limit: int) -> list[NoteMatch]:
        with self._lock:
            self._refresh()
            return [NoteMatch(path, self._date(mtime)) for path, mtime in self.db.execute(
                "SELECT path, mtime_ns FROM files ORDER BY mtime_ns DESC, path LIMIT ?", (limit,),
            )]

    async def recent_notes(self, limit: int = 15) -> list[NoteMatch]:
        return await asyncio.to_thread(self._recent, limit)

    def _embed(self, client: httpx.Client, inputs: list[str], task: str) -> list[list[float]]:
        if self._embed_model.rsplit("/", 1)[-1].split(":", 1)[0] == "nomic-embed-text":
            inputs = [f"{task}: {value}" for value in inputs]
        response = client.post(self._embed_url, json={"model": self._embed_model, "input": inputs,
                                                            # CPU only: gemma fills the 8 GB GPU, and a GPU load would evict it.
                                                            "options": {"num_gpu": 0}})
        response.raise_for_status()
        vectors = response.json()["embeddings"]
        if not isinstance(vectors, list) or len(vectors) != len(inputs):
            raise ValueError("Unexpected embedding count")
        normalized = []
        for vector in vectors:
            if not isinstance(vector, list) or any(type(value) not in (int, float) for value in vector):
                raise ValueError("Invalid embedding")
            norm = math.hypot(*vector)
            if not norm or not math.isfinite(norm):
                raise ValueError("Invalid embedding norm")
            normalized.append([value / norm for value in vector])
        return normalized

    def _combined(self, query: str, keyword: dict[str, str]) -> dict[str, str]:
        # Use BM25 order (whose raw scale varies by query), with a larger weight for cosine similarity.
        scores = {path: 0.25 / math.sqrt(rank) for rank, path in enumerate(keyword, 1)}
        snippets = dict(keyword)
        with httpx.Client(timeout=10, trust_env=False) as client:
            [target] = self._embed(client, [query[:CHUNK_CHARS]], "search_query")
            rows = self.db.execute("""
                SELECT files.path, files.mtime_ns, notes.body, note_embeddings.vectors FROM files
                JOIN notes ON notes.path = files.path
                LEFT JOIN note_embeddings ON note_embeddings.path = files.path
                    AND note_embeddings.mtime_ns = files.mtime_ns AND note_embeddings.model = ?
            """, (self._embed_model,))
            for path, mtime, body, cached in rows:
                chunks = _chunks(body) or [path]
                vectors = json.loads(cached) if cached is not None else []
                if len(vectors) != len(chunks) or any(len(vector) != len(target) for vector in vectors):
                    vectors = []
                    for start in range(0, len(chunks), EMBED_BATCH):
                        vectors.extend(self._embed(client, chunks[start:start + EMBED_BATCH], "search_document"))
                    if any(len(vector) != len(target) for vector in vectors):
                        raise ValueError("Embedding dimensions differ")
                    with self.db:
                        self.db.execute(
                            "INSERT OR REPLACE INTO note_embeddings VALUES (?, ?, ?, ?)",
                            (path, mtime, self._embed_model, json.dumps(vectors)),
                        )
                similarity, best = max((math.fsum(a * b for a, b in zip(target, vector)), index)
                                       for index, vector in enumerate(vectors))
                if similarity >= 0.35:
                    scores[path] = scores.get(path, 0) + 0.75 * similarity
                    snippets.setdefault(path, " ".join(chunks[best].split())[:240])
        return {path: snippets[path] for path in sorted(scores, key=lambda path: (-scores[path], path))}

    def _search(self, query: str, limit: int) -> list[NoteMatch]:
        terms = re.findall(r"\w+", query.lower())[:12]
        if not terms:
            return []
        with self._lock:
            self._refresh()
            matches = dict(self.db.execute(
                "SELECT path, snippet(notes, 1, '', '', ' … ', 32) FROM notes WHERE notes MATCH ? "
                "ORDER BY bm25(notes), path", (" OR ".join(f'"{term}"' for term in terms),),
            ))
            if self._embed_model:
                try:
                    matches = self._combined(query, matches)
                except (httpx.HTTPError, httpx.InvalidURL, ValueError, KeyError, TypeError, OverflowError):
                    if not self._embed_warning:
                        log.warning("Notes embeddings unavailable. Using keyword search.")
                        self._embed_warning = True
            return [NoteMatch(path, self._modified(path), " ".join(matches[path].split()))
                    for path in list(matches)[:limit]]

    async def find_notes(self, query: str, limit: int = 10) -> list[NoteMatch]:
        return await asyncio.to_thread(self._search, query, max(1, min(int(limit), 15)))

    async def search_notes(self, query: str, limit: int = 5) -> str:
        matches = await self.find_notes(query, min(int(limit), 10))
        return "\n".join(f"{note.path} ({note.modified}): {note.snippet}" for note in matches) or "No matching notes."

    def _read(self, path: str, literal: bool) -> str:
        parts = note_parts(path, literal=literal)
        try:
            text = _text(self._read_bytes(parts))
        except FileNotFoundError:
            return f"No note at {path}"
        with self._lock:
            self._refresh()
            modified = self._modified("/".join(parts))
        note_path = "/".join(parts)
        header = f"{note_path} ({modified})" if modified else note_path
        return f"{header}\n{clip(text, MAX_READ_CHARS)}"

    async def read_note(self, path: str, *, literal: bool = False) -> str:
        return await asyncio.to_thread(self._read, path, literal)

    def _replace(self, parts: list[str], text: str):
        """Write a whole note atomically. Only write access to the folder is needed, so notes synced in
        from another device can be updated too. rename replaces a synced symlink; it never writes through it."""
        parent = self._open_dir(parts[:-1], create=True)
        # Syncthing skips .syncthing.*.tmp files, so a half-written note never syncs.
        temp = f".syncthing.hausvogt-{parts[-1]}.tmp"
        try:
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW | os.O_CLOEXEC, 0o660,
                         dir_fd=parent)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(text)
            os.replace(temp, parts[-1], src_dir_fd=parent, dst_dir_fd=parent)
        finally:
            os.close(parent)

    def _save(self, title: str, text: str) -> str:
        name = " ".join(re.sub(r"[^\w\- ]", " ", title).split())[:80] or "Note"
        parts = [self.notes_folder, f"{name}.md"]
        self._replace(parts, clip(text, MAX_NOTE_BYTES // 4).rstrip() + "\n")
        return f"Saved note {'/'.join(parts)}."

    async def save_note(self, title: str, text: str) -> str:
        return await asyncio.to_thread(self._save, title, text)

    def _append_daily(self, lines: list[str], now: datetime) -> str:
        day = now.astimezone(self.tz)
        parts = [DAILY_FOLDER, f"{day:%Y-%m-%d}.md"]
        with self._lock:
            try:
                current = self._read_bytes(parts).decode("utf-8", "replace")
            except FileNotFoundError:
                current = ""
            if len(current.encode()) >= MAX_NOTE_BYTES:
                raise ValueError("Today's daily note is full")
            if current and not current.endswith("\n"):
                current += "\n"
            entries = [f"- {day:%H:%M} " + "\n  ".join(clip(line, 2000).strip().splitlines()) for line in lines]
            self._replace(parts, (current or f"# {day:%A, %B} {day.day}\n\n") + "\n".join(entries) + "\n")
        return f"Added to {'/'.join(parts)}."

    async def log_daily(self, lines: list[str], now: datetime | None = None) -> str:
        """Not a model tool: the scheduler records the owner's top 3 and check-ins."""
        return await asyncio.to_thread(self._append_daily, lines, now or datetime.now(self.tz))

    async def add_to_daily_note(self, text: str) -> str:
        return await self.log_daily([text])

    async def health(self) -> str:
        def count():
            with self._lock:
                self._refresh()
                return self.db.execute("SELECT COUNT(*) FROM files").fetchone()[0]
        return f"ok {await asyncio.to_thread(count)} notes"

    def tools(self) -> list[Tool]:
        string = {"type": "string"}

        return [
            Tool("search_notes", "Search the owner's notes (goals, projects, people, class notes, daily logs) by "
                 "meaning and keywords, including note titles. Returns paths, dates, and snippets.",
                 tool_schema({"query": string, "limit": {"type": "integer", "minimum": 1, "maximum": 10}}, "query"),
                 self.search_notes),
            Tool("read_note", "Read one note by the vault-relative path from search_notes.",
                 tool_schema({"path": string}, "path"), self.read_note),
            Tool("save_note", f"Create or replace a note in the {self.notes_folder}/ folder of the owner's notes, "
                 "such as a plan or a summary the owner asked to keep. Never edits the owner's own notes.",
                 tool_schema({"title": string, "text": string}, "title", "text"), self.save_note, owner_write=True),
            Tool("add_to_daily_note", "Add a dated line to today's daily note, such as a goal, progress, or an idea "
                 "the owner shared.", tool_schema({"text": string}, "text"), self.add_to_daily_note, owner_write=True),
        ]
