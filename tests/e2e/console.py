"""Run an interactive Hausvogt session against the overnight rig's loopback fixtures."""
import argparse
import json
import os
import re
import select
import shutil
import signal
import socketserver
import sqlite3
import subprocess
import sys
import threading
from collections import deque
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from email import policy
from email.utils import format_datetime
from pathlib import Path
from zoneinfo import ZoneInfoNotFoundError

from console_client import DATA_COMMANDS, MAX_REQUEST, parse_command, run_client
from fakes import OWNER_NUMBER, OWNER_UUID, STRANGER_NUMBER, STRANGER_UUID, Mailbox, SignalState, parsed
from overnight import DAY, controlled_hausvogt, drive_tick, write_control
from run import FAKE_ACCOUNT_ENV, HERE, ROOT, FixtureRig, corpus, stop

START_TIMEOUT = 45
READ_COMMANDS = frozenset({"state", "log", "transcript"})


def local_time(value, tz):
    instant = datetime.fromisoformat(value)
    return instant.replace(tzinfo=tz) if instant.tzinfo is None else instant.astimezone(tz)


class ConsoleMailbox(Mailbox):
    def __init__(self, inbox, sent, clock):
        self.clock = clock
        super().__init__(inbox, sent, clock())

    def add(self, folder, mail):
        local_now = self.clock()
        now = local_now.astimezone(timezone.utc)
        oldest = now - timedelta(days=14)
        # Every insertion goes through here, including corpus mail, manual
        # delivery, IMAP APPEND and folder moves. Both wire dates use whole seconds.
        if oldest.microsecond:
            oldest = oldest.replace(microsecond=0) + timedelta(seconds=1)
        mail.received = min(now, max(oldest, mail.received.astimezone(timezone.utc)))
        header = mail.message.get("Date")
        dated = getattr(header, "datetime", None)
        if dated is not None and dated.tzinfo is None:
            dated = dated.replace(tzinfo=local_now.tzinfo)
        if dated is None or not oldest <= dated <= now:
            corrected = min(now, max(oldest, dated or mail.received))
            if header is None:
                mail.message["Date"] = format_datetime(corrected)
            else:
                mail.message.replace_header("Date", format_datetime(corrected))
            mail.raw = mail.message.as_bytes(policy=policy.SMTP)
        return super().add(folder, mail)


def message_state(message):
    fields = {name.lower(): str(message.get(name, "")) for name in
              ("From", "To", "Subject", "Date", "Message-ID", "In-Reply-To", "List-Unsubscribe")}
    body = message.get_body(preferencelist=("plain", "html"))
    return {**fields, "body": body.get_content() if body is not None else ""}


class Console(FixtureRig):
    def __init__(self, options, stopping):
        super().__init__(options, model=os.environ.get("MODEL") or "gemma4:26b",
                         gateway=os.environ.get("OLLAMA_URL") or "http://127.0.0.1:11435")
        self.now = local_time(f"{DAY}T08:00", self.tz)
        self.mail = ConsoleMailbox(corpus("inbox"), corpus("sent"), lambda: self.now)
        self.signal = SignalState(self.tz, self.now)
        self.wave = deque(corpus(options.corpus))
        self.delivered = 0
        self.stopping = stopping

    def wait(self, check, seconds, what):
        def check_running():
            if self.stopping.is_set():
                raise RuntimeError("Console session is stopping")
            return check()

        return super().wait(check_running, seconds, what)

    def clock(self, value):
        if value is not None:
            relative = re.fullmatch(r"([+-]\d+)([dhms])", value)
            if relative:
                amount, unit = relative.groups()
                seconds = {"d": 86400, "h": 3600, "m": 60, "s": 1}[unit]
                now = (self.now.astimezone(timezone.utc)
                       + timedelta(seconds=int(amount) * seconds)).astimezone(self.tz)
            else:
                now = local_time(value, self.tz)
            write_control(self.control, "clock", now.isoformat())
            self.now = now
        return self.now.isoformat()

    def format_replies(self, first):
        with self.signal.changed:
            return "\n".join(f"{number}. {event['message']}"
                             for number, event in enumerate(self.signal.outbound[first:], first + 1))

    def chat(self, options):
        self.wait((self.control / "boot-poll-complete").exists, self.options.triage_timeout,
                  "the initial email poll")
        quote = options.quote_text if options.command == "say" else None
        target = options.target if options.command == "react" else getattr(options, "quote", None)
        with self.signal.changed:
            first = len(self.signal.outbound)
            if target is not None:
                if not 1 <= target <= first:
                    raise ValueError(f"No Hausvogt reply numbered {target}")
                quote = self.signal.outbound[target - 1]["timestamp"]
        if options.command == "react":
            number, uuid = (STRANGER_NUMBER, STRANGER_UUID) if options.stranger else (OWNER_NUMBER, OWNER_UUID)
            self.say("", number=number, uuid=uuid, expect_reply=False, reaction=(options.emoji, quote))
            return self.format_replies(first) or "No reply."
        if options.command == "stranger":
            self.say(options.text, number=STRANGER_NUMBER, uuid=STRANGER_UUID, expect_reply=False)
            return self.format_replies(first) or "No reply."
        self.say(options.text, quote=quote)
        return self.format_replies(first)

    def tick(self, task, when):
        with self.signal.changed:
            first = len(self.signal.outbound)
        if task == "email" and self.wave:
            # Keep the overnight wave separate from the boot snapshot and its production cap.
            self.wait((self.control / "boot-poll-complete").exists, self.options.triage_timeout,
                      "the initial email poll")
            while self.wave:
                self.mail.deliver(self.wave[0], self.now - timedelta(minutes=1))
                self.wave.popleft()
        drive_tick(self, f"{task} {when}" if when else task)
        return self.format_replies(first) or f"Ticked {task}."

    def deliver(self, options):
        date = local_time(options.date, self.tz) if options.date is not None else self.now
        self.delivered += 1
        entry = {"id": f"console-{self.delivered}", "from": options.sender, "subject": options.subject,
                 "body": options.body, "date": date.isoformat()}
        if options.unsubscribe is not None:
            entry["headers"] = {"List-Unsubscribe": f"<{options.unsubscribe}>"}
        self.mail.deliver(entry, self.now)
        return f"Delivered INBOX UID {entry['uid']}."

    def state(self):
        with self.mail.lock:
            mailbox = {folder: {uid: (mail.message, mail.received, sorted(mail.flags)) for uid, mail in mails.items()}
                       for folder, mails in self.mail.folders.items()}
            smtp = list(self.mail.smtp_messages)
            smtp_connections = self.mail.smtp_connections
        folders = {folder: {uid: {**message_state(message), "received": received.isoformat(), "flags": flags}
                            for uid, (message, received, flags) in mails.items()}
                   for folder, mails in mailbox.items()}
        approvals = self.query("SELECT pending.*, signal_approvals.number FROM pending "
                               "LEFT JOIN signal_approvals ON pending.id = signal_approvals.action_id "
                               "ORDER BY signal_approvals.number, pending.rowid")
        return json.dumps({
            "clock": self.clock(None),
            "model_busy": bool(self.activity()[1][1]),
            "folders": folders,
            "smtp_connections": smtp_connections,
            "smtp_envelopes": [{"from": sender, "to": recipients, "message": message_state(parsed(raw))}
                               for sender, recipients, raw in smtp],
            "pending_approvals": approvals,
            "todos": self.query("SELECT * FROM todos ORDER BY id"),
            "sender_rules": self.query("SELECT * FROM senders ORDER BY pattern"),
        }, ensure_ascii=False, indent=2)

    def transcript(self):
        with self.signal.changed:
            inbound = list(self.signal.inbound)
            outbound = list(self.signal.outbound)
        numbers = {event["timestamp"]: number for number, event in enumerate(outbound, 1)}
        messages = [(event["timestamp"], f"{numbers[event['timestamp']]}. Hausvogt: {event['message']}")
                    for event in outbound]
        for event in inbound:
            timestamp, data = event["timestamp"], event["dataMessage"]
            sender = "Owner" if event["sourceUuid"] == OWNER_UUID else "Stranger"
            if reaction := data.get("reaction"):
                target = numbers.get(reaction["targetSentTimestamp"], "?")
                messages.append((timestamp, f"{sender} reacted {reaction['emoji']} to #{target}"))
                continue
            quoted = numbers.get(data.get("quote", {}).get("id"))
            if quoted is not None:
                sender += f" (quoted #{quoted})"
            messages.append((timestamp, f"{sender}: {data['message']}"))
        return "\n".join(line for _, line in sorted(messages))

    def dispatch(self, options):
        match options.command:
            case "say" | "stranger" | "react":
                return self.chat(options)
            case "tick":
                return self.tick(options.task, options.when)
            case "clock":
                return self.clock(options.value)
            case "deliver":
                return self.deliver(options)
            case "state":
                return self.state()
            case "transcript":
                return self.transcript()
            case "log":
                with self.logfile.open(encoding="utf-8", errors="replace") as log:
                    return "".join(deque(log, maxlen=options.lines)).rstrip("\n")
            case _:
                raise ValueError("Unsupported data command")


def unique_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON field")
    return result


def decode_request(line):
    if len(line) > MAX_REQUEST or not line.endswith(b"\n"):
        raise ValueError("Expected one newline-terminated JSON request")
    request = json.loads(line.decode("utf-8"), object_pairs_hook=unique_object)
    if not isinstance(request, dict) or request.keys() != {"scope", "command", "args"}:
        raise ValueError("Expected scope, command and args")
    scope, command, args = request["scope"], request["command"], request["args"]
    if not isinstance(command, str) or not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
        raise ValueError("Expected a command string and an array of argument strings")
    if scope == "operator" and command == "stop" and not args:
        return None
    if scope != "data" or command not in DATA_COMMANDS:
        raise ValueError("Unsupported command for request scope")
    return parse_command([command, *args], "console", wire=True)


class ControlHandler(socketserver.StreamRequestHandler):
    timeout = 5

    def handle(self):
        with suppress(ConnectionError, TimeoutError):
            try:
                options = decode_request(self.rfile.readline(MAX_REQUEST + 1))
                output = self.server.dispatch(options)
                reply = {"ok": True, "output": output}
            except (ValueError, RuntimeError, OSError, OverflowError, sqlite3.Error) as exc:
                reply = {"ok": False, "output": str(exc)}
            self.wfile.write(json.dumps(reply).encode() + b"\n")


class ControlServer(socketserver.ThreadingUnixStreamServer):
    # Shutdown waits for session cleanup before acknowledging stop. Closing the
    # listener must leave that handler able to send its reply to the client.
    block_on_close = False
    timeout = 0.15
    cleanup_error = None

    def __init__(self, path, rig, stopping, cleaned):
        super().__init__(str(path), ControlHandler)
        self.rig = rig
        self.stopping = stopping
        self.cleaned = cleaned
        self.turn = threading.Lock()

    def dispatch(self, options):
        if options is None:
            self.stopping.set()
            self.cleaned.wait()
            if self.cleanup_error is not None:
                raise RuntimeError(self.cleanup_error)
            return "Stopped."
        if self.stopping.is_set():
            raise RuntimeError("Console session is stopping")
        if options.command in READ_COMMANDS or (options.command == "clock" and options.value is None):
            return self.rig.dispatch(options)
        with self.turn:
            if self.stopping.is_set():
                raise RuntimeError("Console session is stopping")
            return self.rig.dispatch(options)


def session_directory(name):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name):
        raise ValueError("Session name must contain letters, digits, dots, underscores or hyphens")
    home = Path(os.environ.get("SWARM_HOME") or "~/.swarm").expanduser()
    return (home / "console").resolve() / name


def require_fake_accounts(env, *, pending=()):
    foreign = [name for name, value in os.environ.items()
               if name.startswith(("SIGNAL_", "IMAP_")) and name not in pending and value and value != env.get(name)]
    if foreign:
        raise ValueError(f"Console requires its own fake accounts. Unset {', '.join(sorted(foreign))}")


def child_environment(repo, env):
    require_fake_accounts(env)
    env.update(PYTHONPATH=str(repo), UV_PROJECT_ENVIRONMENT=str(repo / ".venv"))


def announce(ok, output):
    print(json.dumps({"ok": ok, "output": output}), flush=True)


def serve(options, directory):
    stopping, cleaned = threading.Event(), threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stopping.set())
    ready = False
    server = None
    try:
        rig = Console(options, stopping)
        python = options.repo / ".venv" / "bin" / "python"
        if not python.is_file():
            python = ROOT / ".venv" / "bin" / "python"
            if not python.is_file():
                python = Path(sys.executable)
        command = [str(python), str(HERE / "overnight_child.py")]
        path = directory / "control.sock"
        with ControlServer(path, rig, stopping, cleaned) as server:
            path.chmod(0o600)
            with controlled_hausvogt(rig, directory, command,
                                     configure_env=lambda env: child_environment(options.repo, env)):
                if stopping.is_set():
                    raise RuntimeError("Console startup was interrupted")
                announce(True, f"Started {options.session} at {path}")
                ready = True
                while not stopping.is_set() and rig.process.poll() is None:
                    server.handle_request()
        return 0
    except (OSError, ValueError, RuntimeError, ZoneInfoNotFoundError, subprocess.SubprocessError) as exc:
        if ready:
            print(str(exc), file=sys.stderr)
        else:
            log_path = directory / "hausvogt.log"
            tail = "\n".join(log_path.read_text(errors="replace").splitlines()[-8:]) if log_path.exists() else ""
            announce(False, f"{exc}\n{tail}".rstrip())
        return 1
    finally:
        try:
            shutil.rmtree(directory)
        except FileNotFoundError:
            pass
        except OSError as exc:
            if server is not None:
                server.cleanup_error = f"Could not clean session directory: {exc}"
            raise
        finally:
            cleaned.set()


def start(options, directory):
    require_fake_accounts(FAKE_ACCOUNT_ENV, pending=("SIGNAL_PORT", "IMAP_PORT"))
    options.repo = options.repo.resolve()
    if not (options.repo / "hausvogt" / "main.py").is_file():
        raise ValueError(f"No Hausvogt source tree at {options.repo}")
    if directory.is_relative_to(options.repo) or directory.is_relative_to(ROOT):
        raise ValueError("Set SWARM_HOME outside the Hausvogt source trees")
    directory.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        directory.mkdir(mode=0o700)
    except FileExistsError:
        raise ValueError(f"Session already exists at {directory}") from None
    created = directory.stat()

    worker = "import sys\nsys.path.insert(0, sys.argv.pop(1))\nfrom console import worker_main\nworker_main()"
    args = [sys.executable, "-I", "-B", "-c", worker, str(HERE), "--session", options.session,
            "--repo", str(options.repo), "--tz", options.tz, "--corpus", options.corpus]
    try:
        with (directory / "console.log").open("w", encoding="utf-8") as log:
            process = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                       stderr=log, start_new_session=True)
    except BaseException:
        shutil.rmtree(directory)
        raise

    with process.stdout:
        try:
            readable, _, _ = select.select([process.stdout], [], [], START_TIMEOUT)
            if not readable:
                raise TimeoutError("Timed out waiting for the console process to start")
            line = process.stdout.readline()
            if not line:
                raise RuntimeError("Console process exited during startup")
            result = json.loads(line)
            if not result["ok"]:
                process.wait()
                raise RuntimeError(result["output"])
        except BaseException:
            process.terminate()
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                stop(process)
            # A failure before the supervisor installed its cleanup can leave the directory behind.
            with suppress(FileNotFoundError):
                if os.path.samestat(directory.stat(), created):
                    shutil.rmtree(directory)
            raise
    return result["output"]


def start_options(argv):
    parser = argparse.ArgumentParser(prog="console.py start", allow_abbrev=False)
    parser.add_argument("--session", required=True)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--tz", default="America/Denver")
    parser.add_argument("--corpus", choices=("overnight",), default="overnight")
    options = parser.parse_args(argv)
    options.turn_timeout = 300
    options.triage_timeout = 3600
    return options


def worker_main():
    options = start_options(sys.argv[1:])
    raise SystemExit(serve(options, session_directory(options.session)))


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    try:
        if argv and argv[0] == "start":
            options = start_options(argv[1:])
            print(start(options, session_directory(options.session)))
            return 0

        parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False,
                                         usage="%(prog)s start --repo DIR --session NAME [OPTIONS]\n"
                                               "       %(prog)s --session NAME COMMAND [ARGS ...]",
                                         epilog="Commands: " + ", ".join(sorted(DATA_COMMANDS | {"stop"})))
        parser.add_argument("--session", required=True)
        parser.add_argument("args", nargs=argparse.REMAINDER)
        options = parser.parse_args(argv)
        return run_client(session_directory(options.session) / "control.sock", options.args,
                          "console.py --session NAME")
    except (OSError, ValueError, RuntimeError, KeyboardInterrupt) as exc:
        print(str(exc) or "Console interrupted", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
