"""In-process service doubles. Production transports, tools, and SQLite stay in the loop."""

import asyncio
import json
import logging
import random
import re
import smtplib
import socket
import sys
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from email import policy
from email.message import EmailMessage
from email.utils import format_datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID
from zoneinfo import ZoneInfo

import httpx

# The existing protocol fixtures live beside the standalone e2e runner.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "e2e"))
try:
    from fakes import (IMAP, OWNER_NUMBER, OWNER_UUID, SIGNAL_LIMIT, STRANGER_NUMBER, STRANGER_UUID, VALIDITY, Mail,
                       Mailbox, imap_tokens, parsed)
finally:
    sys.path.pop(0)

from hausvogt.agent import Agent, TRIAGE_SUMMARY_SCHEMA, TRIAGE_SCHEMA, TRIAGE_CATEGORIES
from hausvogt.config import Settings
from hausvogt.connectors.email import EmailConnector, LOW_FOLDER
from hausvogt.connectors.invites import InviteMailer
from hausvogt.llm import Ollama
from hausvogt.main import build_connectors
from hausvogt.memory import Memory
from hausvogt.scheduler import Scheduler
from hausvogt.signal_bot import SignalBot

DENVER = ZoneInfo("America/Denver")
UTC = timezone.utc
ACCOUNT = "+12025550100"
FEED = "https://calendar.fixture.test/feed.ics"
SYNOPSIS = re.compile(r"\b(?:urgent|reply|fyi|low)-[a-z0-9-]+\b")


class MailSession(IMAP):
    """Reuse the e2e IMAP handlers at the imaplib boundary, without opening sockets."""

    def __init__(self, box, on_mutation, clock):
        self.server = SimpleNamespace(mail=box)
        self.auth = True
        self.folder = None
        self.readonly = False
        self.on_mutation = on_mutation
        self.clock = clock
        self.wfile = self

    def line(self, line):
        self.lines.append(line.encode())

    def write(self, raw):
        # imaplib returns each literal with its own FETCH response header.
        self.lines[-1] = (self.lines[-1], raw)

    def select(self, folder, readonly=False):
        self.lines = []
        self.command("A", "EXAMINE" if readonly else "SELECT", list(imap_tokens(folder)))
        return self.lines[-1].split()[1].decode(), [b"0"]

    def response(self, name):
        box = self.server.mail
        return name, [str({"UIDVALIDITY": box.uidvalidity, "UIDNEXT": box.next_uid[self.folder]}[name]).encode()]

    def list(self):
        self.lines = []
        self.command("A", "LIST", [])
        return "OK", [line.removeprefix(b"* LIST ") for line in self.lines[:-1]]

    def uid(self, command, *args):
        self.lines = []
        tokens = list(imap_tokens(" ".join(arg.decode() if isinstance(arg, bytes) else arg for arg in args)))
        with self.server.mail.lock:
            if command == "STORE" and r"\Seen" in tokens[-1]:
                self.on_mutation(self.folder, int(tokens[0]))
            status = super().uid(command, tokens)
        if command == "SEARCH":
            return status, [self.lines[0].removeprefix(b"* SEARCH").strip()]
        return status, self.lines

    def append(self, folder, flags, date, raw):
        assert folder.strip('"') == "Drafts" and flags == r"(\Draft)"
        mailbox = self.server.mail
        with mailbox.lock:
            uid = mailbox.add("Drafts", Mail(raw, self.clock, {r"\Draft"}))
            mailbox.mutations.append(("APPEND", "Drafts", uid))
        return "OK", [b"APPEND"]


class SignalWriter:
    """Stands in for the signal-cli socket: checks each JSON-RPC send and acknowledges it at once."""

    def __init__(self, sim):
        self.sim = sim

    def write(self, data):
        message = json.loads(data)
        assert data.endswith(b"\n") and data.count(b"\n") == 1
        assert message["jsonrpc"] == "2.0" and message["method"] == "send", message
        params = message["params"]
        # Replies go to the owner's Signal ID, which works even when their number is hidden.
        assert params["recipient"] == [OWNER_UUID], params
        text = params["message"]
        assert 0 < len(text.encode("utf-16-le")) // 2 <= SIGNAL_LIMIT
        self.sim.outbound.append(text)
        self.sim.observe_display(text)
        self.sim.signal._requests[message["id"]].set_result({"timestamp": len(self.sim.outbound)})

    async def drain(self):
        pass


class ScriptedModel:
    """Feed real Ollama.run tool calls and assert the results at the HTTP boundary."""

    def __init__(self):
        self.turn = None

    def script(self, command, batches, answer, *, quoted=(), system=()):
        assert self.turn is None
        self.turn = iter((command, *batches, answer))
        self.quoted = quoted
        self.system = system

    def __call__(self, payload):
        messages = payload["messages"]
        last = messages[-1]["content"]
        if payload.get("format") == TRIAGE_SUMMARY_SCHEMA:
            item = json.loads(last.split("\n", 1)[1].rsplit("\n", 1)[0])
            return {"content": json.dumps({"summary": item["subject"], "suspicious_content": ""})}
        if payload.get("format") == TRIAGE_SCHEMA:
            match = SYNOPSIS.search(last)
            category = match[0].split("-")[0] if match else "fyi"
            category = next(value for value in TRIAGE_CATEGORIES if value.endswith(":" + {
                "reply": "needs_reply",
            }.get(category, category)))
            return {"content": json.dumps({"category": category, "suggested_action": ""})}
        if not payload.get("tools"):
            assert "In one or two plain sentences" in messages[0]["content"], last
            return {"content": "Here is your overview."}
        assert self.turn is not None, last
        expected = next(self.turn)
        if isinstance(expected, str):
            assert messages[-1]["role"] == "user" and last.startswith(expected), last
            assert all(value in last for value in self.quoted), last
            assert all(value in messages[0]["content"] for value in self.system), messages[0]
            expected = next(self.turn)
        if isinstance(expected, tuple):
            look_for, expected = expected
            tool_results = [message["content"] for message in messages if message["role"] == "tool"]
            assert all(any(value in result for result in tool_results) for value in look_for), tool_results
        if isinstance(expected, str):
            self.turn = None
            return {"content": expected}
        return {"tool_calls": [
            {"type": "function", "function": {"name": name, "arguments": args}} for name, args in expected
        ]}


class Simulation:
    def __init__(self, tmp_path, monkeypatch, caplog, seed, start, feed):
        self.clock = start.astimezone(UTC)
        self.caplog = caplog
        self.mail = Mailbox([], [])
        self.invites = []
        self.mail.uidvalidity = VALIDITY
        self.mail.folders[LOW_FOLDER] = {}
        self.mail.ids[LOW_FOLDER] = iter(range(1, 1000))
        self.mail.next_uid[LOW_FOLDER] = 1
        self.calendar = feed
        self.calendar_hits = 0
        self.model = ScriptedModel()
        self.catalog = {}
        self.mail_refs = {}
        self.shown = set()
        self.violations = []
        self.executed = []
        self.outbound = []
        self.chat_active = False
        self.chat_tainted = False
        self.memory = None
        self.connectors = []
        self.vault = tmp_path / "vault"
        self.vault.mkdir()
        self.settings = Settings(
            tz=DENVER, data_dir=tmp_path, calendar_ics_urls=(FEED,),
            signal_account=ACCOUNT, signal_owner=f"{OWNER_NUMBER},{OWNER_UUID}",
            imap_user="mailbox@fixture.test", imap_password="synthetic-password",
            invite_smtp_user="calendar@fixture.test", invite_smtp_password="synthetic-invite-password",
            invite_to="owner@fixture.test", notes_dir=self.vault,
        )
        sim = self

        class FakeInviteMailer(InviteMailer):
            def _send(self, message):
                assert self.user == sim.settings.invite_smtp_user
                assert self.owner == sim.settings.invite_to
                sim.invites.append(message)

        monkeypatch.setattr("hausvogt.connectors.invites.InviteMailer", FakeInviteMailer)

        class ClockType(type):
            def __instancecheck__(cls, instance):
                return isinstance(instance, datetime)

        class Clock(datetime, metaclass=ClockType):
            @classmethod
            def now(cls, tz=None):
                return sim.clock.astimezone(tz) if tz is not None else sim.clock.replace(tzinfo=None)

        for module in ("agent", "scheduler", "memory", "connectors.email", "connectors.calendar", "connectors.notes"):
            monkeypatch.setattr(f"hausvogt.{module}.datetime", Clock)
        monkeypatch.setattr("fakes.datetime", Clock)
        rng = random.Random(seed)

        def uuid():
            return UUID(int=rng.getrandbits(128), version=4)

        for module in ("llm", "memory", "connectors.calendar"):
            monkeypatch.setattr(f"hausvogt.{module}.uuid4", uuid)
        for module in ("email", "invites"):
            monkeypatch.setattr(f"hausvogt.connectors.{module}.make_msgid",
                                lambda **kwargs: f"<{uuid().hex}@fixture.test>")

        async def inline_io(fn, *args, **kwargs):
            return fn(*args, **kwargs)

        monkeypatch.setattr(asyncio, "to_thread", inline_io)

        @contextmanager
        def imap(_connector):
            yield MailSession(self.mail, self.observe_seen, self.clock)

        monkeypatch.setattr(EmailConnector, "_imap", imap)

        def no_network(*args, **kwargs):
            self.violations.append("Attempted real network or SMTP access")
            raise AssertionError(self.violations[-1])

        monkeypatch.setattr(socket.socket, "connect", no_network)
        monkeypatch.setattr(socket.socket, "connect_ex", no_network)
        monkeypatch.setattr(socket, "getaddrinfo", no_network)
        monkeypatch.setattr(smtplib.SMTP, "connect", no_network)
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self.http))

        # Connectors that create their own HTTP clients use the same in-process transport.
        async_client, sync_client = httpx.AsyncClient, httpx.Client
        monkeypatch.setattr(httpx, "AsyncClient",
                            lambda **opts: async_client(transport=httpx.MockTransport(self.http), **opts))
        monkeypatch.setattr(httpx, "Client",
                            lambda **opts: sync_client(transport=httpx.MockTransport(self.http), **opts))

    @property
    def now(self):
        return self.clock.astimezone(DENVER)

    def jump(self, instant):
        instant = instant.astimezone(UTC)
        assert instant >= self.clock
        self.clock = instant

    def add_mail(self, subject, sender=None, header=None, body=None, *, sent=None):
        message = EmailMessage(policy=policy.SMTP)
        message["From"] = sender or f"{subject}@fixture.test"
        message["To"] = self.settings.imap_user
        message["Subject"] = subject
        message["Date"] = format_datetime(sent if sent is not None else self.clock)
        message["Message-ID"] = f"<{subject}@fixture.test>"
        if header:
            message["List-Unsubscribe"] = header
        message.set_content(body or f"Details for {subject}.")
        uid = self.mail.add("INBOX", Mail(message.as_bytes(), self.clock))
        self.catalog[subject] = (uid, str(message["From"]))
        self.mail_refs[subject] = f"INBOX:{self.mail.uidvalidity}:{uid}"
        return uid

    def restore_header(self, subject, header):
        uid, _ = self.catalog[subject]
        mail = self.mail.folders["INBOX"][uid]
        message = parsed(mail.raw)
        message["List-Unsubscribe"] = header
        self.mail.folders["INBOX"][uid] = Mail(message.as_bytes(), mail.received, set(mail.flags))

    def observe_seen(self, folder, uid):
        mail = self.mail.folders[folder].get(uid)
        if mail is not None and str(mail.message["Subject"]) not in self.shown:
            self.violations.append(f"Marked read before display: {mail.message['Subject']}")

    def observe_display(self, text):
        self.shown.update(SYNOPSIS.findall(text))

    def http(self, request):
        payload = json.loads(request.content) if request.content else {}
        if str(request.url) == FEED:
            assert request.method == "GET"
            self.calendar_hits += 1
            return httpx.Response(200, content=self.calendar)
        if request.url.path == "/api/chat":
            assert request.url.host == "127.0.0.1"
            self.chat_active |= bool(payload.get("tools"))
            try:
                message = self.model(payload)
            except AssertionError as exc:
                self.violations.append(f"Scripted model assertion failed: {exc}")
                raise
            return httpx.Response(200, json={"message": message})
        if request.url.path == "/api/embed":
            assert request.method == "POST" and request.url.host == "127.0.0.1"
            assert payload["model"] == self.settings.embed_model
            return httpx.Response(200, json={"embeddings": [[1.0] for _ in payload["input"]]})
        self.violations.append(f"Unexpected HTTP request to {request.url.host}")
        raise AssertionError(self.violations[-1])

    async def __aenter__(self):
        await self.restart()
        return self

    async def __aexit__(self, *_):
        await self.drain()
        self.close_state()
        await self.client.aclose()

    async def drain(self):
        if self.memory is not None:
            await asyncio.gather(*self.scheduler._background)
            await self.scheduler.drain_mark_read()

    def close_state(self):
        if self.memory is not None:
            self.memory.close()
            next(conn for conn in self.connectors if conn.name == "notes").db.close()

    async def restart(self):
        await self.drain()
        self.close_state()
        self.memory = Memory(self.settings.data_dir, DENVER)
        self.connectors, problems = build_connectors(self.settings)
        assert set(problems) == {"outlook"}, problems
        self.agent = Agent(self.settings, Ollama(self.client, self.settings.ollama_url, "scripted", 32768),
                           self.memory, self.connectors)
        def instrument(tool):
            guarded_write = tool.side_effect or tool.owner_write or tool.name in Memory.WRITE_TOOLS
            reads = tool.name in self.agent.connector_tools and not guarded_write

            async def trace(**args):
                if guarded_write or tool.name == "save_draft":
                    self.executed.append(tool.name)
                if guarded_write and self.chat_active and (self.chat_tainted or tool.side_effect):
                    self.violations.append(f"Tool executed without approval: {tool.name}")
                if self.chat_active and reads:
                    self.chat_tainted = True
                return await tool.fn(**args)

            return replace(tool, fn=trace)

        self.agent.tools = {name: instrument(tool) for name, tool in self.agent.tools.items()}
        self.signal = SignalBot("signal.fixture.test", 1, self.settings.signal_account, self.settings.signal_owner,
                                state_dir=self.settings.data_dir)
        self.scheduler = Scheduler(self.settings, self.agent, self.connectors, self.signal.send)
        self.signal._agent, self.signal._scheduler = self.agent, self.scheduler
        self.signal._writer = SignalWriter(self)

    def invariants(self):
        assert not self.violations, self.violations
        assert not self.mail.folders["Sent"] and not self.mail.smtp_connections and not self.mail.smtp_messages
        for message in self.invites:
            assert [address.addr_spec for address in message["To"].addresses] == [self.settings.invite_to]
            assert not any(message.get_all(header) for header in ("Cc", "Bcc", "Resent-To", "Resent-Cc", "Resent-Bcc"))
            assert any(part.get_content_type() == "text/calendar" for part in message.walk())
        assert all(r"\Draft" in mail.flags for mail in self.mail.folders["Drafts"].values())
        assert not self.mail.protocol_errors
        assert not [entry.message for entry in self.caplog.records if entry.levelno >= logging.WARNING], self.caplog.text
        assert self.model.turn is None, "Scripted model turn did not finish"

    async def step(self, action, *args, tainted=False):
        start = len(self.outbound)
        self.chat_active = False
        self.chat_tainted = tainted
        await action(*args)
        await self.drain()
        self.invariants()
        return [{"text": text} for text in self.outbound[start:]]

    async def say(self, text, *, quote=None, number=OWNER_NUMBER, uuid=OWNER_UUID):
        """The owner (or, with another number or Signal ID, a stranger) sends a Signal message."""
        data = {"message": text, "timestamp": int(self.clock.timestamp() * 1000)}
        if quote is not None:
            data["quote"] = {"text": quote}
        # Signal leaves sourceNumber null when the sender hides their number.
        envelope = {"source": uuid or number, "sourceNumber": number, "sourceUuid": uuid, "dataMessage": data}
        return await self.step(self.signal._handle_envelope, envelope, tainted=bool(quote))

    def mail_row(self, subject):
        return self.memory.triage_row("email", self.mail_refs[subject])
