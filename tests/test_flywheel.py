"""Offline regressions for the owner fixture and the local merge gates."""
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def test_console_dates_cover_seed_delivery_and_imap_append(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "tests/e2e"))
    from console import ConsoleMailbox
    from fakes import Mail, parsed

    now = datetime(2032, 3, 15, 10, 30, 0, 400000, tzinfo=timezone.utc)
    old = now - timedelta(days=50)
    future = now + timedelta(days=1)
    seed = {"id": "seed", "subject": "date fixture", "date": old.isoformat(), "body": "synthetic"}
    box = ConsoleMailbox([seed.copy()], [seed.copy()], lambda: now)
    box.deliver({**seed, "date": future.isoformat()}, future)
    draft = Mail(b"Subject: draft\r\n\r\nfixture body", old)
    box.add("Drafts", draft)
    for folder in box.folders.values():
        for message in folder.values():
            assert now - timedelta(days=14) <= parsed(message.raw)["Date"].datetime <= now
            assert now - timedelta(days=14) <= message.received <= now


def test_console_rejects_inherited_account_before_launch(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "tests/e2e"))
    from console import main

    monkeypatch.setenv("IMAP_HOST", "mail.example.invalid")
    monkeypatch.setenv("SWARM_HOME", str(tmp_path))
    assert main(["start", "--repo", str(ROOT), "--session", "foreign"]) == 1
    assert not (tmp_path / "console").exists()


def test_tester_cannot_select_or_stop_a_session(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts/flywheel"))
    import tester

    for command in (["--session", "other", "clock"], ["stop"], ["start"]):
        assert tester.console(command, None, None, 5)["exit"] != 0


def test_tester_build_prompt_caps_large_transcript_and_state(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts/flywheel"))
    import tester

    history = [
        {"argv": ["state"], "exit": 0, "output": "S1 " * 2000},
        {"argv": ["transcript"], "exit": 0, "output": "T1 " * 25000},
        {"argv": ["state"], "exit": 0, "output": "S2 " * 1000},
    ]
    prompt = tester.build_prompt("brief", history, max_bytes=16_000)
    assert len(prompt.encode("utf-8")) <= 16_000
    assert "[superseded by later state call]" in prompt
    assert "S2 " in prompt


def test_round_retries_retests_merges_and_keeps_failing_branch(tmp_path):
    # Real git worktrees, commits, unit checks and runner. Only the model,
    # delegate edits and the interactive console are substituted.
    repo, swarm, bin_dir = (tmp_path / name for name in ("repo", "swarm", "bin"))
    bin_dir.mkdir()
    shutil.copytree(ROOT / "scripts", repo / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
    (repo / ".venv").symlink_to(Path(sys.executable).parent.parent, target_is_directory=True)
    (repo / ".gitignore").write_text(".venv\n__pycache__/\n")
    (repo / "tests/e2e").mkdir(parents=True)
    (repo / "deploy/tests").mkdir(parents=True)
    (repo / "deploy/tests/test_smoke.py").write_text("def test_smoke():\n    import product\n")
    (repo / "product.py").write_text('version = 1\n')
    shutil.copy(ROOT / "tests/e2e/console_client.py", repo / "tests/e2e")
    (repo / "tests/e2e/console.py").write_text("""
import os, sys
from pathlib import Path
session = Path(os.environ["SWARM_HOME"]) / "console" / sys.argv[sys.argv.index("--session") + 1]
if "start" in sys.argv:
    session.mkdir(parents=True)
else:
    session.rmdir()
""")
    finding = {"id": "retry", "feature": "inbox", "severity": "high", "expected": "display list",
               "observed": "missing list", "repro": ["./console.py say /inbox"]}
    other = {**finding, "id": "broken", "feature": "todos", "severity": "low"}
    mock_tester = """
import json, sys
from pathlib import Path
output = sys.argv[sys.argv.index("--output") + 1]
scratch = Path(sys.argv[sys.argv.index("--scratch") + 1])
if output == "verdict.json":
    verdict = "PASS" if scratch.name.startswith("attempt-2") else "FAIL"
    content = json.dumps({"verdict": verdict, "evidence": "observed list on replay"})
else:
    content = FINDINGS
(scratch / output).write_text(content)
"""
    reports = "\n".join(map(json.dumps, (other, finding))) + "\n"
    (repo / "scripts/flywheel/tester.py").write_text(mock_tester.replace("FINDINGS", repr(reports)))
    fixer = bin_dir / "codex-delegate"
    fixer.write_text("""#!/usr/bin/env python3
import sys
from pathlib import Path
tree = Path(sys.argv[sys.argv.index("--cwd") + 1])
prompt = Path(sys.argv[sys.argv.index("--prompt-file") + 1]).read_text()
path = tree / "product.py"
with path.open("a") as f:
    f.write("raise ValueError('failed unit check')\\n" if '"id": "broken"' in prompt else "version += 1\\n")
""")
    fixer.chmod(0o755)
    env = {**os.environ, "SWARM_HOME": str(swarm), "PATH": f"{bin_dir}:{os.environ['PATH']}",
           "GIT_AUTHOR_NAME": "Fixture", "GIT_COMMITTER_NAME": "Fixture",
           "GIT_AUTHOR_EMAIL": "fixture@example.invalid", "GIT_COMMITTER_EMAIL": "fixture@example.invalid"}

    def run(*args):
        return subprocess.run(args, cwd=repo, env=env, check=True, text=True, capture_output=True).stdout

    run("git", "init", "-q", "-b", "main")
    run("git", "add", ".")
    run("git", "commit", "-qm", "fixture")
    run("scripts/flywheel.sh", "--rounds", "3")
    ledger = [json.loads(row) for row in (swarm / "flywheel/known.jsonl").read_text().splitlines()]
    assert [(r["id"], r["status"]) for r in ledger] == [("retry", "fixed"), ("broken", "open")]
    assert run("git", "rev-parse", "HEAD").strip() == ledger[0]["commit"]
    assert "raise ValueError" not in (repo / "product.py").read_text()
    assert len(list((swarm / "wt").iterdir())) == 1
    assert not any((swarm / "console").iterdir())
    assert "No new findings" in (swarm / "flywheel/report.md").read_text()
    assert run("git", "status", "--porcelain") == ""


def test_console_accepts_a_leading_program_name(tmp_path):
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "flywheel"))
    import tester
    client = tmp_path / "client.py"
    client.write_text("import sys; print(' '.join(sys.argv[2:]))")
    for args in (["./console.py", "say", "/help"], ["say", "/help"]):
        result = tester.console(args, client, tmp_path / "sock", 10)
        assert result["exit"] == 0 and "say /help" in result["output"], result
    assert tester.console(["./console.py"], client, tmp_path / "sock", 10)["exit"] == 2
