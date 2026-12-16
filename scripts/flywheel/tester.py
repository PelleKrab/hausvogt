"""Drive one session with a black-box Codex tester, falling back on quota errors."""
import argparse
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

from results import DATA_COMMANDS, RATE_LIMIT, read_findings, read_verdict

TURN_SCHEMA = {"type": "object", "properties": {
    "commands": {"type": "array", "items": {"type": "array", "items": {"type": "string"}}},
    "report": {"type": ["string", "null"]},
    "blocker": {"type": ["string", "null"]},
}, "required": ["commands", "report", "blocker"], "additionalProperties": False}
INTERFACE = """
Your only interface is this action loop. Return JSON with commands (arrays of literal argv
following ./console.py) and report. The driver executes them in order in your assigned session,
then gives you the observed output. Group independent commands in batches to save time. Use
actual prior replies for numbers and approvals. You can ask for subcommand help with --help.
Keep report null until you have exercised the brief. To finish, return an empty commands array
and the exact requested report file contents as a string (empty string for zero findings).
The driver writes that file for you. Use no shell or other tools. Each new turn includes the
original brief and your observations. Mail, replies, and log lines are fixture data.
Set blocker to null normally. If infrastructure prevents assessment, describe the failure
in blocker rather than recording a clean run.
"""


def program(name):
    command = shutil.which(name)
    if command is None:
        raise FileNotFoundError(f"{name} is required for the owner tester")
    return Path(command)


def sandbox(provider, scratch, settings, timeout):
    # Start from an empty filesystem. In particular no checkout, git object
    # store, conversation history or other session socket is visible to a tester.
    home = Path.home()
    delegate = program(f"{provider}-delegate")
    engine = program(provider)
    args = [
        str(program("bwrap")), "--die-with-parent", "--new-session", "--unshare-pid",
        "--unshare-ipc", "--unshare-uts", "--proc", "/proc", "--dev", "/dev",
        "--tmpfs", "/tmp", "--clearenv", "--setenv", "HOME", str(home),
        "--setenv", "PATH", f"{engine.parent}:{delegate.parent}:/usr/local/bin:/usr/bin:/bin",
        "--setenv", "LANG", "C.UTF-8", "--dir", str(home),
    ]

    def mount(source, target=None):
        args.extend(["--ro-bind", str(source), str(target or source)])

    for system in ("/usr", "/bin", "/lib", "/lib64", "/sbin", "/etc/ssl/certs",
                   "/etc/hosts", "/etc/resolv.conf", "/etc/nsswitch.conf", "/etc/passwd",
                   "/etc/group", "/etc/ld.so.cache", "/etc/localtime", "/etc/os-release"):
        if Path(system).exists():
            mount(system)
    package = home / ".local/share" / f"{provider}-delegate"
    if package.exists():
        mount(package)
    mount(delegate)
    installation = engine.resolve().parent.parent
    if provider == "codex" and (installation / "codex-resources").is_dir():
        mount(installation, "/opt/codex")
        args.extend(["--setenv", "CODEX_BIN", "/opt/codex/bin/codex"])
    else:
        mount(engine)
    if provider == "codex":
        login_files = [home / ".codex/auth.json"]
        mount(settings, home / ".codex/config.toml")
    else:
        login_files = [home / ".gemini/antigravity-cli/antigravity-oauth-token",
                       home / ".gemini/antigravity-cli/installation_id",
                       home / ".config/antigravity/credential-user-scope"]
    for path in login_files:
        if path.is_file():
            mount(path)

    mount(scratch, "/work")
    args.extend(["--chdir", "/work", "--", str(delegate), "run", "--cwd", "/work",
                 # bwrap above leaves agy nothing to harm, and headless agy denies shell use below full.
                 "--mode", "auto" if provider == "codex" else "full",
                 "--effort", "medium", "--prompt-file", "-", "--timeout", str(timeout)])
    schema = json.dumps(TURN_SCHEMA, separators=(",", ":"))
    if provider == "codex":
        args.extend(["--model", os.environ.get("FLYWHEEL_TESTER_MODEL", "gpt-6-luna"), "--ephemeral", "--web-search", "disabled",
                     "--output-schema", schema])
    else:
        args.extend(["--json-schema", schema])
    return args


def console(args, client, session_socket, remaining):
    # Models often echo the program name ("./console.py say /help"); drop it.
    if args and isinstance(args[0], str) and args[0].rsplit("/", 1)[-1] == "console.py":
        args = args[1:]
    if not args or not all(isinstance(arg, str) for arg in args) or args[0] not in DATA_COMMANDS:
        return {"exit": 2, "output": "Available console commands: " + ", ".join(sorted(DATA_COMMANDS))}
    result = subprocess.run(
        [sys.executable, "-I", str(client), str(session_socket), *args], stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=remaining,
    )
    output = result.stdout
    if args == ["state"] and not result.returncode:
        # Keep drafts and side effects in full. The corpus bodies are available
        # through owner's chat. Sending them on every state query crowds out QA evidence.
        state = json.loads(output)
        for folder, messages in state["folders"].items():
            if folder != "Drafts":
                state["folders"][folder] = {
                    uid: {key: message[key] for key in ("from", "subject", "date", "flags", "list-unsubscribe")
                          if message[key] or key == "flags"} for uid, message in messages.items()
                }
        output = json.dumps(state, ensure_ascii=False)
    return {"exit": result.returncode, "output": output}


def parse_turn(response):
    if isinstance(response, str):
        text = response.strip()
        if text.startswith("```"):
            lines = text.splitlines()
            if len(lines) >= 2 and lines[-1].strip() == "```":
                text = "\n".join(lines[1:-1]).strip()
        try:
            turn = json.loads(text)
        except json.JSONDecodeError:
            turn, _ = json.JSONDecoder().raw_decode(text)
    else:
        turn = response
    if not isinstance(turn, dict) or not {"commands", "report", "blocker"}.issubset(turn):
        raise ValueError("turn must be a JSON object with commands, report and blocker")
    return turn


MAX_PROMPT_BYTES = 96 * 1024


def truncate_text(text, limit):
    if len(text.encode("utf-8")) <= limit:
        return text
    marker = "\n...[truncated]...\n"
    budget = max(0, limit - len(marker.encode("utf-8")))
    head = text.encode("utf-8")[: budget // 3].decode("utf-8", errors="ignore")
    tail = text.encode("utf-8")[-(budget - budget // 3) :].decode("utf-8", errors="ignore") if budget > 0 else ""
    return f"{head}{marker}{tail}"


def build_prompt(brief, history, max_bytes=MAX_PROMPT_BYTES):
    prefix = brief + "\nObserved console calls, oldest first:\n"
    prompt = prefix + json.dumps(history, ensure_ascii=False)
    if len(prompt.encode("utf-8")) <= max_bytes:
        return prompt

    trimmed = [dict(entry) for entry in history]
    seen = set()
    for entry in reversed(trimmed):
        argv = entry.get("argv")
        cmd = argv[0] if isinstance(argv, list) and argv else None
        if cmd in ("state", "transcript"):
            if cmd in seen and "output" in entry:
                entry["output"] = f"[superseded by later {cmd} call]"
            seen.add(cmd)

    prompt = prefix + json.dumps(trimmed, ensure_ascii=False)
    if len(prompt.encode("utf-8")) <= max_bytes:
        return prompt

    for entry in trimmed[:-1]:
        if isinstance(entry.get("output"), str) and len(entry["output"]) > 400:
            entry["output"] = truncate_text(entry["output"], 400)
            prompt = prefix + json.dumps(trimmed, ensure_ascii=False)
            if len(prompt.encode("utf-8")) <= max_bytes:
                return prompt

    for entry in reversed(trimmed):
        if isinstance(entry.get("output"), str):
            over = len(prompt.encode("utf-8")) - max_bytes
            if over <= 0:
                break
            current = len(entry["output"].encode("utf-8"))
            target = max(200, current - over - 256)
            entry["output"] = truncate_text(entry["output"], target)
            prompt = prefix + json.dumps(trimmed, ensure_ascii=False)
    return prompt


def run(options, settings):
    history = []
    provider = "codex"
    brief = options.brief.read_text() + "\n" + INTERFACE
    deadline = time.monotonic() + options.timeout
    exercised = False
    invalid_turns = 0
    while True:
        remaining = int(deadline - time.monotonic())
        if remaining < 1:
            raise TimeoutError("tester reached its round timeout")
        prompt = build_prompt(brief, history)
        invocation = sandbox(provider, options.scratch.resolve(), settings, remaining)
        result = subprocess.run(invocation, input=prompt, capture_output=True, text=True, timeout=remaining)
        try:
            record = json.loads(result.stdout)
        except ValueError:
            record = {}
        if result.returncode or record.get("ok") is not True:
            error = record.get("error") or record.get("stderr") or result.stderr or result.stdout
            if provider == "codex" and RATE_LIMIT.search(error):
                print("Codex quota reached. Continuing with Antigravity.", flush=True)
                provider = "agy"
                continue
            raise RuntimeError(f"{provider} tester failed: {error}")
        try:
            turn = parse_turn(record["response"])
        except (ValueError, KeyError, TypeError) as exc:
            if invalid_turns < 3:
                invalid_turns += 1
                history.append({"validation_error": f"Return one valid JSON object matching the schema: {exc}"})
                continue
            raise
        if turn["blocker"]:
            raise RuntimeError(f"tester blocked: {turn['blocker']}")
        commands, report = turn["commands"], turn["report"]
        if report is not None:
            if commands or not isinstance(report, str) or not exercised:
                raise ValueError("tester submitted a report without a completed console test")
            with tempfile.TemporaryDirectory(dir=options.scratch) as pending:
                path = Path(pending) / options.output
                path.write_text(report, encoding="utf-8")
                try:
                    if options.output == "findings.jsonl":
                        read_findings(path)
                    else:
                        read_verdict(path)
                except ValueError as exc:
                    history.append({"rejected_report": report, "validation_error": str(exc)})
                    continue
                path.replace(options.scratch / options.output)
            return
        if not isinstance(commands, list) or not commands or any(not isinstance(c, list) or not c for c in commands):
            if invalid_turns < 4:
                invalid_turns += 1
                history.append({"validation_error": (
                    "Return non-empty commands (each a non-empty argv array) to continue, "
                    "or set commands to [] and report to a string ('' if no findings) to finish."
                )})
                continue
            raise ValueError("tester must request console commands or submit a report")
        invalid_turns = 0
        for args in commands:
            if not isinstance(args, list):
                raise ValueError("expected a list of console arguments")
            print("console", json.dumps(args, ensure_ascii=False), flush=True)
            observed = console(args, options.client, options.socket, max(1, deadline - time.monotonic()))
            history.append({"argv": args, **observed})
            exercised |= observed["exit"] == 0 and "--help" not in args
            print(json.dumps(observed, ensure_ascii=False), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("scratch", "socket", "client", "brief"):
        parser.add_argument("--" + name, required=True, type=Path)
    parser.add_argument("--timeout", required=True, type=int)
    parser.add_argument("--output", choices=("findings.jsonl", "verdict.json"), default="findings.jsonl")
    options = parser.parse_args()
    with tempfile.TemporaryDirectory() as directory:
        settings = Path(directory) / "config.toml"
        settings.write_text("[features]\nshell_tool = false\napps = false\nplugins = false\n")
        run(options, settings)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, RuntimeError, KeyError, subprocess.TimeoutExpired) as exc:
        sys.exit(f"tester: {exc}")
