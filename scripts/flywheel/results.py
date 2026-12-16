"""Validate tester artifacts before they enter a brief or the flywheel ledger."""

import argparse
import json
import os
import re
import shlex
import stat
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tests" / "e2e"))
from console_client import DATA_COMMANDS, parse_command


SEVERITY = {name: rank for rank, name in enumerate(("critical", "high", "medium", "low"))}
FIELDS = {"id", "feature", "severity", "repro", "expected", "observed"}
ARTIFACT_LIMIT = 256 * 1024
RATE_LIMIT_PATTERN = (
    r"spend.?cap|rate.?limit|usage.?limit|quota|429|too many requests|exhausted|"
    r"limit reached|try again (in|at|later)"
)
RATE_LIMIT = re.compile(RATE_LIMIT_PATTERN, re.I)


def read_artifact(path):
    # Reject symlinks and special files before reading tester-controlled content.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise ValueError(f"{path} must be a regular file")
        data = source.read(ARTIFACT_LIMIT + 1)
    if len(data) > ARTIFACT_LIMIT:
        raise ValueError(f"{path} exceeds {ARTIFACT_LIMIT} bytes")
    return data.decode("utf-8")


def json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON field {key!r}")
        result[key] = value
    return result


def load_json(data):
    return json.loads(data, object_pairs_hook=json_object)


def required_text(record, field):
    value = record.get(field)
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise ValueError(f"{field} must be nonempty text without NUL bytes")
    return value


def finding(record):
    if not isinstance(record, dict) or record.keys() != FIELDS:
        raise ValueError(f"finding fields must be {', '.join(sorted(FIELDS))}")
    for field in sorted(FIELDS - {"repro"}):
        required_text(record, field)
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,47}", record["id"]):
        raise ValueError("id must be 1–48 lowercase letters, digits or hyphens and start with a letter or digit")
    if record["severity"] not in SEVERITY:
        raise ValueError(f"severity must be one of {', '.join(SEVERITY)}")
    if not isinstance(record["repro"], list) or not record["repro"]:
        raise ValueError("repro must be a nonempty array of console command lines")
    commands = []
    for command in record["repro"]:
        if not isinstance(command, str) or any(char in command for char in "\0\r\n"):
            raise ValueError("each repro command must be a single line of text")
        argv = shlex.split(command)
        if len(argv) < 2 or argv[0] != "./console.py" or argv[1] not in DATA_COMMANDS:
            raise ValueError("each repro command must start with ./console.py and an interactive subcommand")
        parse_command(argv[1:], "./console.py", wire=True)
        # Keep the command as data and represent parsed arguments as shell literals.
        commands.append(shlex.join(argv))
    record = {**record, "repro": commands}
    if len(json.dumps(record)) + 1 > ARTIFACT_LIMIT:
        raise ValueError("normalized finding exceeds artifact size limit")
    return record


def read_findings(path):
    findings = []
    ids = set()
    for number, line in enumerate(read_artifact(path).split("\n"), 1):
        if not line.strip():
            continue
        try:
            record = finding(load_json(line))
            if record["id"] in ids:
                raise ValueError(f"duplicate finding id {record['id']!r}")
        except ValueError as error:
            raise ValueError(f"{path}:{number}: {error}") from error
        ids.add(record["id"])
        findings.append(record)
    return findings


def dedupe_key(record):
    return tuple(" ".join(required_text(record, field).split()).casefold() for field in ("feature", "expected"))


def known_keys(path):
    try:
        source = path.open(encoding="utf-8")
    except FileNotFoundError:
        return set()
    keys = set()
    with source:
        for number, line in enumerate(source, 1):
            if not line.strip():
                continue
            try:
                record = load_json(line)
                if not isinstance(record, dict):
                    raise ValueError("known finding must be a JSON object")
                keys.add(dedupe_key(record))
            except ValueError as error:
                raise ValueError(f"{path}:{number}: {error}") from error
    return keys


def select(findings, known, limit):
    for record in sorted(findings, key=lambda record: SEVERITY[record["severity"]]):
        key = dedupe_key(record)
        if key in known:
            continue
        if limit == 0:
            break
        known.add(key)
        limit -= 1
        yield record


def read_verdict(path):
    verdict = load_json(read_artifact(path))
    if not isinstance(verdict, dict) or verdict.keys() != {"verdict", "evidence"}:
        raise ValueError("verdict fields must be verdict and evidence")
    if verdict["verdict"] not in ("PASS", "FAIL"):
        raise ValueError("verdict must be PASS or FAIL")
    required_text(verdict, "evidence")
    return verdict


def append_entry(path, entry):
    with path.open("a+b") as ledger:
        size = ledger.seek(0, os.SEEK_END)
        prefix = b""
        if size:
            ledger.seek(-1, os.SEEK_END)
            if ledger.read(1) != b"\n":
                prefix = b"\n"
        ledger.write(prefix + (json.dumps(entry) + "\n").encode("ascii"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("findings")
    check.add_argument("path", type=Path)
    choose = commands.add_parser("select")
    choose.add_argument("path", type=Path)
    choose.add_argument("known", type=Path)
    choose.add_argument("limit", type=int)
    identify = commands.add_parser("id")
    identify.add_argument("path", type=Path)
    verdict = commands.add_parser("verdict")
    verdict.add_argument("path", type=Path)
    record = commands.add_parser("record")
    record.add_argument("path", type=Path)
    record.add_argument("known", type=Path)
    record.add_argument("status", choices=("fixed", "open"))
    record.add_argument("branch")
    record.add_argument("commit")
    args = parser.parse_args()
    try:
        if args.command == "verdict":
            result = read_verdict(args.path)
            print(json.dumps(result))
            return int(result["verdict"] == "FAIL")

        findings = read_findings(args.path)
        if args.command == "select":
            if args.limit < 1:
                raise ValueError("selection limit must be positive")
            findings = select(findings, known_keys(args.known), args.limit)
        if args.command in {"id", "record"}:
            if len(findings) != 1:
                raise ValueError("expected exactly one finding")
            if args.command == "id":
                print(findings[0]["id"])
            else:
                entry = {**findings[0], "status": args.status, "branch": args.branch, "commit": args.commit}
                append_entry(args.known, entry)
            return 0
        for entry in findings:
            print(json.dumps(entry))
        return 0
    except (OSError, ValueError, RecursionError) as error:
        print(f"flywheel results: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
