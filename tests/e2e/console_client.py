"""Standalone console client. Copy this file wherever testers run.

The UNIX socket accepts one UTF-8 JSON line per connection. A request is
{"scope":"data","command":"say","args":["/help"]}. The reply is one JSON line
with "ok" (boolean) and "output" (string). A tester proxy should forward only
requests with scope "data" and a command in DATA_COMMANDS. Shutdown is
{"scope":"operator","command":"stop","args":[]}. Startup is local to console.py.
"""
import argparse
import json
import socket
import sys

DATA_COMMANDS = frozenset({"say", "stranger", "react", "tick", "clock", "deliver", "state", "transcript", "log"})
MAX_REQUEST = 1024 * 1024


class RequestParser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


def command_parser(prog, *, wire=False):
    cls = RequestParser if wire else argparse.ArgumentParser
    parser = cls(prog=prog, add_help=not wire, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)

    def add(name, help_text):
        return commands.add_parser(name, help=help_text, add_help=not wire, allow_abbrev=False)

    say = add("say", "send a message as the Signal owner")
    say.add_argument("text")
    quote = say.add_mutually_exclusive_group()
    quote.add_argument("--quote", type=int, metavar="N")
    quote.add_argument("--quote-text", metavar="TEXT")
    add("stranger", "send a message from a different Signal identity").add_argument("text")
    react = add("react", "react to a numbered Hausvogt message")
    react.add_argument("emoji")
    react.add_argument("target", type=int, metavar="N")
    react.add_argument("--stranger", action="store_true", help="react from a different Signal identity")
    tick = add("tick", "run a scheduler task")
    tick.add_argument("task", choices=("email", "calendar", "notifications", "brief"))
    tick.add_argument("when", nargs="?", choices=("morning", "evening"))
    add("clock", "read or set the fixture clock").add_argument("value", nargs="?", metavar="ISO|+2h")
    mail = add("deliver", "deliver a message to fake IMAP")
    mail.add_argument("--from", dest="sender", required=True)
    mail.add_argument("--subject", required=True)
    mail.add_argument("--body", required=True)
    mail.add_argument("--date", metavar="ISO")
    mail.add_argument("--unsubscribe", metavar="URL")
    add("state", "print mailbox and Hausvogt state as JSON")
    add("transcript", "print all Signal messages")
    add("log", "tail Hausvogt's log").add_argument("lines", type=int, default=40, nargs="?", metavar="N")
    add("stop", "stop the session (operator)")
    return parser


def parse_command(argv, prog, *, wire=False):
    parser = command_parser(prog, wire=wire)
    options = parser.parse_args(argv)
    if options.command == "tick" and (options.task == "brief") != (options.when is not None):
        parser.error("tick brief requires morning or evening")
    if options.command == "log" and options.lines < 0:
        parser.error("log line count must be nonnegative")
    return options


def run_client(path, argv, prog):
    options = parse_command(argv, prog)
    command = options.command
    request = {"scope": "data" if command in DATA_COMMANDS else "operator",
               "command": command, "args": argv[1:]}
    try:
        payload = json.dumps(request).encode() + b"\n"
        if len(payload) > MAX_REQUEST:
            raise ValueError("Console request is too large")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(5)
            connection.connect(str(path))
            connection.sendall(payload)
            connection.settimeout(None)
            with connection.makefile("rb") as response:
                reply = json.loads(response.readline())
        if not isinstance(reply["ok"], bool) or not isinstance(reply["output"], str):
            raise ValueError("Invalid console response")
        ok, output = reply["ok"], reply["output"]
    except (OSError, ValueError, TypeError, KeyError) as exc:
        ok, output = False, f"{path}: {exc}"
    if output:
        print(output, file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0],
                                     usage="%(prog)s SOCKET COMMAND [ARGS ...]")
    parser.add_argument("socket")
    parser.add_argument("args", nargs=argparse.REMAINDER)
    options = parser.parse_args(argv)
    return run_client(options.socket, options.args, f"{parser.prog} SOCKET")


if __name__ == "__main__":
    raise SystemExit(main())
