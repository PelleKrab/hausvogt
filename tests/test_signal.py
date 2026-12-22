import asyncio
import base64
import json
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx

from hausvogt import signal_bot
from hausvogt.memory import Memory
from hausvogt.signal_bot import SignalBot, normalize_number
from hausvogt.workspace import FILE_BYTES
from test_egress import workspace_server


class FakeWriter:
    """Captures JSON-RPC requests and immediately acknowledges each one."""

    def __init__(self, bot):
        self.bot = bot
        self.sent = []

    def write(self, data):
        message = json.loads(data)
        self.sent.append(message)
        future = self.bot._requests.get(message.get("id"))
        if future is not None and not future.done():
            future.set_result({"timestamp": 1000 + len(self.sent)})

    async def drain(self):
        pass

    def messages(self):
        return [m["params"]["message"] for m in self.sent if m.get("method") == "send"]


def envelope(text, source="+1 (555) 123-4567", quote=None, *, quote_id=None):
    data = {"message": text}
    if quote is not None:
        data["quote"] = {"text": quote}
        if quote_id is not None:
            data["quote"].update(id=quote_id, authorNumber="+19998887777")
    return {"sourceNumber": source, "dataMessage": data}


def reaction(emoji, timestamp, source="+1 (555) 123-4567", remove=False, author="+19998887777"):
    return {"sourceNumber": source, "dataMessage": {"reaction": {
        "emoji": emoji, "targetAuthor": author, "targetSentTimestamp": timestamp, "isRemove": remove}}}


def make_bot(memory=None, **agent_methods):
    bot = SignalBot("127.0.0.1", 1, "+19998887777", "+1 (555) 123-4567")
    bot._writer = FakeWriter(bot)
    pending = {}

    def assign_number(action_id):
        number = len(pending) + 1
        pending[number] = action_id
        return number

    async def resolve(decision, action_id):
        number = next(number for number, value in pending.items() if value == action_id)
        del pending[number]
        return await agent_methods["resolve_action"](decision, action_id)

    agent = {**agent_methods, "resolve_action": resolve}
    lists = {}
    bot._agent = SimpleNamespace(**agent, memory=memory or SimpleNamespace(
        signal_approval_number=assign_number, signal_approvals=lambda: pending, pending_mail_action=lambda _: None,
        numbered_list=lambda name: lists.get(name, []), save_numbered_list=lists.__setitem__,
    ))
    bot._scheduler = SimpleNamespace(is_top3_answer=lambda text, **_: False, now=lambda: datetime.now(timezone.utc))
    return bot


def test_number_normalization_ignores_formatting():
    assert normalize_number("+1 (555) 123-4567") == "+15551234567"
    assert normalize_number("15551234567") == "15551234567"
    assert normalize_number(" +1-555-123-4567 ") == "+15551234567"


def test_only_the_owner_is_answered():
    seen = []

    async def chat(text, quoted=""):
        seen.append(text)
        return SimpleNamespace(text="hi", actions=[])

    bot = make_bot(chat=chat)
    asyncio.run(bot._handle_envelope(envelope("hello", source="+14440000000")))
    assert seen == [] and bot._writer.messages() == []  # stranger ignored
    asyncio.run(bot._handle_envelope(envelope("hello")))
    assert seen == ["hello"] and bot._writer.messages() == ["hi"]


def test_image_mode_only_sends_owner_prompt_and_returns_png(tmp_path, monkeypatch):
    png = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a5cUAAAAASUVORK5CYII="
    marker = tmp_path / "enabled"
    marker.touch()
    monkeypatch.setattr(signal_bot, "_IMAGE_MODE", marker)
    bot = make_bot()
    seen = []
    client = httpx.AsyncClient

    def generate(request):
        assert str(request.url) == "http://127.0.0.1:12345/v1/images/generations"
        assert bot._writer.messages() == ["Generating, about a minute"]
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"data": [{"b64_json": png}]})

    monkeypatch.setattr(signal_bot.httpx, "AsyncClient",
                        lambda **kwargs: client(transport=httpx.MockTransport(generate), **kwargs))
    asyncio.run(bot._handle_envelope(envelope("Stranger prompt", source="+14440000000")))
    assert bot._writer.sent == []
    asyncio.run(bot._handle_envelope(envelope("Draw a barn owl", quote="Private calendar entry")))
    assert seen == [{"prompt": "Draw a barn owl", "n": 1, "size": "512x512", "output_format": "png"}]
    params = bot._writer.sent[-1]["params"]
    assert params["recipient"] == [bot.owner]
    assert params["attachments"] == [f"data:image/png;filename=hausvogt.png;base64,{png}"]


def test_image_mode_leaves_commands_responsive_and_restores_chat(tmp_path, monkeypatch):
    marker = tmp_path / "enabled"
    marker.touch()
    monkeypatch.setattr(signal_bot, "_IMAGE_MODE", marker)
    client = httpx.AsyncClient
    started, finish = asyncio.Event(), asyncio.Event()
    resolved = []

    async def generate(request):
        started.set()
        await finish.wait()
        return httpx.Response(503)

    async def resolve_action(decision, action_id):
        resolved.append((decision, action_id))
        return "Approved."

    async def chat(text, quoted=""):
        return SimpleNamespace(text=f"Chat: {text}", actions=[])

    monkeypatch.setattr(signal_bot.httpx, "AsyncClient",
                        lambda **kwargs: client(transport=httpx.MockTransport(generate), **kwargs))
    bot = make_bot(chat=chat, resolve_action=resolve_action)
    bot._agent.memory.signal_approval_number("draft")

    async def run():
        await bot._handle_envelope(envelope("SD_CPP_EXTRA_ARGS: {}"))
        assert bot._writer.messages() == ["Send a plain text image prompt."]
        task = asyncio.create_task(bot._handle_envelope(envelope("Draw a barn owl")))
        await asyncio.wait_for(started.wait(), 1)
        await bot._handle_envelope(envelope("/help"))
        assert "/help — commands" in bot._writer.messages()[-1]
        await bot._handle_envelope(envelope("approve 1"))
        assert resolved == [("approve", "draft")]
        await bot._handle_envelope(envelope("Draw a sparrow"))
        assert bot._writer.messages()[-1] == "An image is already generating."
        finish.set()
        await task
        assert bot._writer.messages()[-1] == "I couldn't generate the image. Please try again."
        marker.unlink()
        await bot._handle_envelope(envelope("hello"))
        assert bot._writer.messages()[-1] == "Chat: hello"

    asyncio.run(run())


def test_owner_can_list_and_receive_workspace_text_attachments(tmp_path):
    async def run():
        async with workspace_server(tmp_path) as (workspace, files):
            bot = make_bot(workspace=workspace)
            await workspace.write_file("report.md", "Résumé\n")
            await bot._handle_envelope(envelope("/files", source="+14440000000"))
            await bot._handle_envelope(envelope("/file 1", source="+14440000000"))
            assert bot._writer.sent == []
            await bot._handle_envelope(envelope("/file 1"))
            assert "Send /files" in bot._writer.messages()[-1]
            await bot._handle_envelope(envelope("/files"))
            assert bot._writer.messages()[-1] == "1. report.md"
            # Adding a file that sorts earlier must preserve the numbering the owner saw.
            await workspace.write_file("first.txt", "Other text")
            await bot._handle_envelope(envelope("/file 1"))
            message = bot._writer.sent[-1]
            assert message["method"] == "send"
            assert message["params"]["recipient"] == [bot.owner]
            [attachment] = message["params"]["attachments"]
            header, encoded = attachment.split(",", 1)
            assert header == "data:text/plain;filename=report.md.txt;base64"
            assert base64.b64decode(encoded) == "Résumé\n".encode()
            for content in (b"binary\x00", b"x" * (FILE_BYTES + 1)):
                (files / "report.md").write_bytes(content)
                await bot._handle_envelope(envelope("/file 1"))
                assert "attachments" not in bot._writer.sent[-1]["params"]
            await bot._handle_envelope(envelope("/file ../report.md"))
            assert "Use /file N" in bot._writer.messages()[-1]

    asyncio.run(run())


def test_owner_with_a_hidden_number_is_recognized_by_signal_id():
    seen = []

    async def chat(text, quoted=""):
        seen.append(text)
        return SimpleNamespace(text="hi", actions=[])

    owner_id = "A03AA1AF-1F48-4D90-B8F3-F26D734452BD"
    bot = make_bot(chat=chat)
    agent, scheduler = bot._agent, bot._scheduler
    bot.__init__("127.0.0.1", 1, "+19998887777", f"+1 (555) 123-4567, {owner_id}")
    bot._writer, bot._agent, bot._scheduler = FakeWriter(bot), agent, scheduler
    # Signal leaves out a hidden number: the envelope carries only the sender's ID.
    stranger = {"source": "b03aa1af-1f48-4d90-b8f3-f26d734452bd", "sourceUuid": "b03aa1af-1f48-4d90-b8f3-f26d734452bd",
                "sourceNumber": None, "dataMessage": {"message": "hello"}}
    asyncio.run(bot._handle_envelope(stranger))
    assert seen == []
    owner = {**stranger, "source": owner_id.lower(), "sourceUuid": owner_id.lower()}
    asyncio.run(bot._handle_envelope(owner))
    assert seen == ["hello"]
    # Replies go to the ID, which works whether or not the owner's number is discoverable.
    [request] = [m for m in bot._writer.sent if m["method"] == "send"]
    assert request["params"]["recipient"] == [owner_id.lower()]


def test_reply_quote_is_forwarded_to_chat():
    captured = {}

    async def chat(text, quoted=""):
        captured.update(text=text, quoted=quoted)
        return SimpleNamespace(text="ok", actions=[])

    bot = make_bot(chat=chat)
    asyncio.run(bot._handle_envelope(envelope("do this", quote="Move UID 5 to Spam")))
    assert captured == {"text": "do this", "quoted": "Move UID 5 to Spam"}


def test_staged_action_is_approved_by_number():
    resolved = []

    async def chat(text, quoted=""):
        return SimpleNamespace(text="Staged.", actions=[SimpleNamespace(id="abc", preview=lambda: "Move UID 5 to Spam")])

    async def resolve_action(decision, action_id):
        resolved.append((decision, action_id))
        return "Moved."

    bot = make_bot(chat=chat, resolve_action=resolve_action)
    asyncio.run(bot._handle_envelope(envelope("move the spam")))
    prompt = bot._writer.messages()[-1]
    assert prompt.startswith("1. ") and "Move UID 5 to Spam" in prompt
    assert prompt.endswith('👍 or "approve 1" · 👎 or "decline 1"')

    asyncio.run(bot._handle_envelope(envelope("approve 1")))
    assert resolved == [("approve", "abc")] and bot._writer.messages()[-1] == "Moved."
    # The action is consumed, so a second approval does nothing.
    asyncio.run(bot._handle_envelope(envelope("approve 1")))
    assert resolved == [("approve", "abc")]


def test_several_actions_are_decided_in_one_message():
    from hausvogt.signal_bot import parse_decisions

    assert parse_decisions("approve 2 and 3") == [("approve", 2), ("approve", 3)]
    assert parse_decisions("Approve 2, 3.") == [("approve", 2), ("approve", 3)]
    assert parse_decisions("approve 2 approve 3") == [("approve", 2), ("approve", 3)]
    assert parse_decisions("approve 2 decline 3") == [("approve", 2), ("decline", 3)]
    # One number keeps the single-approval path; anything else is chat.
    for text in ("approve 2", "approve", "approve decline 2", "approve 2 and the rest", "no 2 3 thanks"):
        assert parse_decisions(text) is None

    actions = iter([SimpleNamespace(id=f"a{n}", preview=lambda: "Add event") for n in range(3)])
    resolved = []

    async def chat(text, quoted=""):
        return SimpleNamespace(text="Staged.", actions=[next(actions)])

    async def resolve_action(decision, action_id):
        resolved.append((decision, action_id))
        return f"{decision} {action_id}"

    bot = make_bot(chat=chat, resolve_action=resolve_action)
    for request in ("one", "two", "three"):
        asyncio.run(bot._handle_envelope(envelope(request)))
    asyncio.run(bot._handle_envelope(envelope("approve 2 and 3")))
    assert resolved == [("approve", "a1"), ("approve", "a2")]
    asyncio.run(bot._handle_envelope(envelope("decline 1, 9")))
    assert resolved[-1] == ("reject", "a0")
    assert bot._writer.messages()[-1] == "No action numbered 9 is waiting."


def test_thumbs_reaction_decides_only_its_own_approval_message():
    actions = iter([SimpleNamespace(id=f"a{n}", preview=lambda: "Add event") for n in range(2)])
    resolved = []

    async def chat(text, quoted=""):
        return SimpleNamespace(text="Staged.", actions=[next(actions)])

    async def resolve_action(decision, action_id):
        resolved.append((decision, action_id))
        return "Done."

    bot = make_bot(chat=chat, resolve_action=resolve_action)
    recorded = []
    bot._agent.memory.record_reply_feedback = lambda *args, **kwargs: recorded.append(args)
    asyncio.run(bot._handle_envelope(envelope("one")))
    first = 1000 + len(bot._writer.sent)  # The approval preview is the last message sent.
    asyncio.run(bot._handle_envelope(envelope("two")))
    second = 1000 + len(bot._writer.sent)
    for ignored in (reaction("👍", 999), reaction("❤️", first), reaction("👍", first, remove=True),
                    reaction("👍", first, source="+15550000000")):
        asyncio.run(bot._handle_envelope(ignored))
    assert resolved == []
    asyncio.run(bot._handle_envelope(reaction("👍🏽", second)))
    asyncio.run(bot._handle_envelope(reaction("👎", first)))
    # A decided action can't be decided again by a second reaction.
    asyncio.run(bot._handle_envelope(reaction("👍", first)))
    assert resolved == [("approve", "a1"), ("reject", "a0")]
    assert not recorded


def test_reactions_rate_known_replies_and_only_the_owner_can_teach(tmp_path):
    async def chat(text, quoted=""):
        return SimpleNamespace(text="The reply", actions=[], tools_run=["search_email"])

    memory = Memory(tmp_path)
    bot = make_bot(memory=memory, chat=chat)

    async def run():
        await bot._handle_envelope(envelope("What time is pickup?"))
        for ignored in (
            reaction("👎", 1001, source="+15550000000"), reaction("👎", 999),
            reaction("👎", 1001, author="+15550000000"), reaction("👎", 1001, remove=True),
            envelope("/bad use the wrong source", source="+15550000000"),
        ):
            await bot._handle_envelope(ignored)
        assert not memory.recent_negative_feedback()
        assert bot._writer.messages() == ["The reply"]
        await bot._handle_envelope(reaction("👎", 1001))
        await bot._handle_envelope(reaction("👎", 1001))
        assert bot._writer.messages()[1:] == [
            "Noted. To teach me, reply /bad followed by what I should have done."
        ]
        await bot._handle_envelope(reaction("👍", 1001))
        await bot._handle_envelope(envelope("/feedback"))
        assert "Last 7 days: 👍 1 · 👎 1" in bot._writer.messages()[-1]
        assert "What time is pickup?" in bot._writer.messages()[-1]
        await bot._handle_envelope(envelope("/bad Use the latest pickup time"))
        assert memory.owner_lessons()[0]["note"] == "Use the latest pickup time"

    try:
        asyncio.run(run())
        [reply] = memory.numbered_list("signal-reply-messages").values()
        assert reply["tools"] == ["search_email"] and reply["time"] > 0
    finally:
        memory.close()


def test_thumbs_down_reaction_plus_bad_note_counts_once(tmp_path):
    async def chat(text, quoted=""):
        return SimpleNamespace(text="The reply", actions=[], tools_run=[])

    memory = Memory(tmp_path)
    bot = make_bot(memory=memory, chat=chat)

    async def run():
        await bot._handle_envelope(envelope("What time is pickup?"))
        await bot._handle_envelope(reaction("👎", 1001))
        await bot._handle_envelope(envelope("/bad Check the latest thread", quote="The reply", quote_id=1001))
        await bot._handle_envelope(envelope("/feedback"))
        feedback = bot._writer.messages()[-1]
        assert "Last 7 days: 👍 0 · 👎 1" in feedback
        assert feedback.count("What time is pickup?") == 1
        assert "What time is pickup? — Check the latest thread" in feedback

    try:
        asyncio.run(run())
    finally:
        memory.close()


def test_reply_history_keeps_the_latest_200_timestamps():
    bot = make_bot()

    async def run():
        for i in range(205):
            await bot.send(f"Reply {i}")

    asyncio.run(run())
    assert list(bot._agent.memory.numbered_list("signal-reply-messages")) == [
        str(i) for i in range(1006, 1206)
    ]


def test_decline_rejects_without_running():
    resolved = []

    async def chat(text, quoted=""):
        return SimpleNamespace(text="Staged.", actions=[SimpleNamespace(id="xyz", preview=lambda: "Delete everything")])

    async def resolve_action(decision, action_id):
        resolved.append((decision, action_id))
        return "Action declined."

    bot = make_bot(chat=chat, resolve_action=resolve_action)
    asyncio.run(bot._handle_envelope(envelope("clean up")))
    asyncio.run(bot._handle_envelope(envelope("decline 1")))
    assert resolved == [("reject", "xyz")]


def test_bare_yes_approves_a_single_pending_action():
    async def chat(text, quoted=""):
        return SimpleNamespace(text="Staged.", actions=[SimpleNamespace(id="one", preview=lambda: "Mark read")])

    resolved = []

    async def resolve_action(decision, action_id):
        resolved.append((decision, action_id))
        return "Done."

    bot = make_bot(chat=chat, resolve_action=resolve_action)
    asyncio.run(bot._handle_envelope(envelope("do it")))
    asyncio.run(bot._handle_envelope(envelope("yes")))
    assert resolved == [("approve", "one")]


def test_owner_group_messages_are_ignored(caplog):
    chatted = []
    resolved = []

    async def chat(text, quoted=""):
        chatted.append(text)
        return SimpleNamespace(text="Hi.", actions=[])

    async def resolve_action(decision, action_id):
        resolved.append((decision, action_id))
        return "Done."

    bot = make_bot(chat=chat, resolve_action=resolve_action)
    bot._agent.memory.signal_approval_number("one")

    with caplog.at_level("INFO", logger="hausvogt.signal_bot"):
        for group_key in ("groupInfo", "groupV2"):
            for text in ("yes", "family chat"):
                group_message = envelope(text)
                group_message["dataMessage"][group_key] = {"groupId": "family-id"}
                asyncio.run(bot._handle_envelope(group_message))

    assert bot._agent.memory.signal_approvals() == {1: "one"}
    assert resolved == chatted == bot._writer.messages() == []
    assert caplog.messages == ["Ignoring Signal group message"]

    asyncio.run(bot._handle_envelope(envelope("yes")))
    assert resolved == [("approve", "one")]
    assert chatted == []
    asyncio.run(bot._handle_envelope(envelope("yes")))
    assert chatted == ["yes"]
    assert bot._writer.messages() == ["Done.", "Hi."]


def test_help_needs_no_model_call():
    bot = make_bot()
    asyncio.run(bot._handle_envelope(envelope("/help")))
    assert "Send a message to chat with Hausvogt." in bot._writer.messages()[0]


def test_keepalive_due_respects_the_weekly_interval(tmp_path):
    bot = SignalBot("127.0.0.1", 1, "+19998887777", "+15551234567", state_dir=tmp_path)
    now = time.time()
    assert bot._keepalive_due(now)  # no file yet: treated as overdue
    bot._record_keepalive(now)
    assert not bot._keepalive_due(now + 6 * 24 * 3600)
    assert bot._keepalive_due(now + 8 * 24 * 3600)


def test_link_buttons_become_text_lines():
    bot = make_bot()
    keyboard = [[{"text": "shop.example", "url": "https://shop.example/u"}],
                [{"text": "File all", "callback_data": "lowall:2026-12-10"}]]
    asyncio.run(bot.send("Senders", keyboard=keyboard))
    assert bot._writer.messages() == ["Senders\n\nshop.example: https://shop.example/u"]


def test_direct_message_with_null_group_fields_is_handled():
    chatted = []

    async def chat(text, quoted=""):
        chatted.append(text)
        return SimpleNamespace(text="Hi.", actions=[])

    bot = make_bot(chat=chat)
    message = envelope("hello")
    message["dataMessage"].update(groupInfo=None, groupV2=None)
    asyncio.run(bot._handle_envelope(message))
    assert chatted == ["hello"]


def test_unsubscribe_on_signal_lists_links_as_text_and_claims_the_shown_snapshot(tmp_path):
    from hausvogt.agent import Triage
    from hausvogt.config import Settings
    from hausvogt.connectors.base import Item
    from hausvogt.memory import Memory
    from hausvogt.scheduler import Scheduler

    settings = Settings(data_dir=tmp_path)
    memory = Memory(settings.data_dir, settings.tz)
    try:
        now = datetime.now(settings.tz)
        memory.record_triage(
            "email", Item("email", "m1", "", "", {}),
            Triage("low", "Mail 1", ""), now.timestamp(), None, False,
            "news@example.test", "mailto:unsub@example.test?subject=stop",
        )
        memory.record_triage(
            "email", Item("email", "m2", "", "", {}),
            Triage("low", "Mail 2", ""), now.timestamp(), None, False,
            "deals@shop.example", "https://shop.example/u",
        )
        scheduler = Scheduler(settings, SimpleNamespace(memory=memory), [])

        bot = make_bot()
        bot._scheduler = scheduler
        asyncio.run(bot._handle_envelope(envelope("/unsubscribe")))
        [signal_msg] = bot._writer.messages()
        assert "button below" not in signal_msg
        assert "unsub@example.test" in signal_msg
        assert "shop.example: https://shop.example/u" in signal_msg
        assert "/unsubscribe draft" in signal_msg and "/unsubscribe low" in signal_msg

        # The text commands claim the snapshot Signal displayed, once each.
        from types import MethodType
        from hausvogt.agent import Agent
        drafts = []

        async def save_draft(**fields):
            drafts.append(fields)
        agent = SimpleNamespace(memory=memory, settings=settings,
                                tools={"save_draft": SimpleNamespace(fn=save_draft)})
        bot._agent = SimpleNamespace(
            **{name: MethodType(getattr(Agent, name), agent) for name in ("_draft_unsubscribes", "_file_unsubscribe_senders")},
            memory=bot._agent.memory)
        for text in ("/unsubscribe draft", "/unsubscribe draft", "/unsubscribe low"):
            asyncio.run(bot._handle_envelope(envelope(text)))
        saved, again, filed = bot._writer.messages()[1:]
        assert drafts == [{"to": "unsub@example.test", "subject": "stop", "body": "unsubscribe"}]
        assert saved.startswith("Saved 1 unsubscribe draft") and again == "Already done."
        assert filed.startswith("Set 2 senders to low priority")
        assert memory.sender_rule("deals@shop.example") == "low"

        text, keyboard = scheduler.unsubscribe_text(now)
        assert "• news@example.test (1): by email (unsub@example.test)" in text
        assert "• deals@shop.example (1): link below" in text
        assert keyboard == [[{"text": "shop.example", "url": "https://shop.example/u"}]]
    finally:
        memory.close()


def test_mail_commands_act_on_the_quoted_push_or_the_inbox_number(tmp_path):
    from datetime import datetime
    from hausvogt.agent import Triage
    from hausvogt.config import Settings
    from hausvogt.connectors.base import Item
    from hausvogt.memory import Memory
    from hausvogt.scheduler import MAIL_HINT, Scheduler

    settings = Settings(data_dir=tmp_path)
    memory = Memory(settings.data_dir, settings.tz)
    try:
        now = datetime(2026, 12, 11, 9, tzinfo=settings.tz)
        scheduler = Scheduler(settings, SimpleNamespace(memory=memory), [])
        scheduler.now = lambda: now
        calls = []

        async def mail_action(verb, item_id, source=""):
            calls.append((verb, item_id) if not source else (verb, item_id, source))
            return f"{verb} done."

        bot = make_bot(mail_action=mail_action)
        bot._scheduler = scheduler
        say = lambda text, quote=None: asyncio.run(bot._handle_envelope(envelope(text, quote=quote)))

        # Two urgent pushes; the owner quotes the older one, so matching the latest push would be wrong.
        pushed = {}
        for item_id, summary in (("INBOX:41:5", "Rent is due today"), ("INBOX:41:6", "Server is down")):
            memory.record_triage("email", Item("email", item_id, "", "", {}), Triage("urgent", summary, "Act now"),
                                 now.timestamp(), None, False, "ops@example.test")
            row = memory.triage_row("email", item_id)
            text = scheduler._inbox_line(row) + MAIL_HINT
            asyncio.run(bot.send(text))
            scheduler.remember_push(text, "email", item_id)
            pushed[item_id] = bot._writer.messages()[-1]  # The text as Signal shows it, which a reply quotes.
        say("archive", quote=pushed["INBOX:41:5"])
        assert calls == [("archive", "INBOX:41:5")]
        say("/Ignore.", quote=pushed["INBOX:41:6"])
        assert calls[-1] == ("ignore", "INBOX:41:6")

        # A number picks that entry of the last inbox list, counting from 1.
        listed = [["email", "INBOX:41:7"], ["email", "INBOX:41:8"], ["email", "INBOX:41:9"], ["outlook", "AAMk1"]]
        memory.save_numbered_list("inbox:signal", [listed, listed])
        say("reply 2")
        assert calls[-1] == ("reply", "INBOX:41:8") and bot._writer.messages()[-1] == "reply done."
        # The number wins over a quoted push.
        say("archive 3", quote=pushed["INBOX:41:5"])
        assert calls[-1] == ("archive", "INBOX:41:9")
        assert len(calls) == 4

        # A quote that matches no push, a missing quote, and an out-of-range number explain and do nothing.
        say("archive", quote="🔴 Urgent: Something else entirely\nFrom: nobody@example.test")
        assert bot._writer.messages()[-1].startswith("Quote the urgent email's message")
        say("reply")
        assert bot._writer.messages()[-1].startswith("Quote the urgent email's message")
        say("archive 5")
        assert bot._writer.messages()[-1] == "The last list had 4 emails. Use numbers 1 to 4."
        say("archive 0")
        assert bot._writer.messages()[-1] == "The last list had 4 emails. Use numbers 1 to 4."
        # Only actionable email sources can be archived or replied to, but quoting any mail source and replying ignore works.
        say("archive 4")
        assert bot._writer.messages()[-1] != "Archived." and "archived or answered" in bot._writer.messages()[-1]
        assert "Proton Mail" not in bot._writer.messages()[-1]
        assert len(calls) == 4
        # Quoting a non-actionable (e.g. Outlook) urgent push and replying "ignore" also works.
        memory.record_triage("outlook", Item("outlook", "AAMk2", "", "", {}), Triage("urgent", "Outlook alert", "Act"),
                             now.timestamp(), None, False, "boss@corp.example")
        outlook_text = scheduler._inbox_line(memory.triage_row("outlook", "AAMk2")) + MAIL_HINT
        asyncio.run(bot.send(outlook_text))
        scheduler.remember_push(outlook_text, "outlook", "AAMk2")
        say("ignore", quote=bot._writer.messages()[-1])
        assert calls[-1] == ("ignore", "AAMk2", "outlook")
        assert len(calls) == 5
    finally:
        memory.close()


def test_approval_preview_keeps_markdown_and_ordinary_chat_does_not():
    bot = make_bot()
    action = SimpleNamespace(id="a1", preview=lambda: "send_email body: pay **now**")
    asyncio.run(bot._send_approval(action))
    asyncio.run(bot.send("pay **now**"))
    preview, chat = bot._writer.messages()
    assert preview.startswith("1. send_email body: pay **now**\n") and chat == "pay now"


def test_bulk_and_malformed_archive_or_reply_commands_do_not_call_model():
    chatted = []

    async def chat(text, quoted=""):
        chatted.append(text)
        return SimpleNamespace(text="Unexpected model call", actions=[])

    bot = make_bot(chat=chat)
    for text in ("/reply all", "reply all", "/archive all", "archive all", "/archive 1 2", "/reply foo"):
        asyncio.run(bot._handle_envelope(envelope(text)))
    assert chatted == []
    messages = bot._writer.messages()
    assert messages[0] == messages[1] == "Bulk /reply is not supported. Use /reply N for one email from /inbox."
    assert messages[2] == messages[3] == (
        "Bulk /archive is not supported. Use /archive N for one email from the last list, or /ignore all to clear the list."
    )
    assert messages[4] == 'Use /archive N with one number from /inbox, or quote an urgent alert and reply "archive".'
    assert messages[5] == 'Use /reply N with one number from /inbox, or quote an urgent alert and reply "reply".'
