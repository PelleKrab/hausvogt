import io
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from scripts.dashboard import server


SLOT = "slot print_timing: id  0 | task 94577 | "
OPERATOR = "slot   operator(): id  0 | task 94577 | "
TURN = "2026-12-13 19:36:09,001 INFO Chat turn timing: "
GIN = '[GIN] 2026/12/13 - 19:36:09 | 200 |   10.27s |       127.0.0.1 | POST     "/api/chat"'


def journal(ts, message, unit="ollama.service"):
    return json.dumps({
        "MESSAGE": message, "__REALTIME_TIMESTAMP": str(ts), "_SYSTEMD_UNIT": unit,
        "_PID": "1234", "UNTRUSTED_FIELD": "private@example.org",
    })


def api_request(metrics, path="/api/metrics", host="localhost:8765"):
    request = io.BytesIO(f"GET {path} HTTP/1.1\r\nHost: {host}\r\n\r\n".encode())
    response = []
    connection = SimpleNamespace(makefile=lambda *args: request, sendall=response.append)
    instance = SimpleNamespace(server_port=8765, metrics=metrics)
    server.Handler(connection, ("127.0.0.1", 12345), instance)
    headers, body = b"".join(response).split(b"\r\n\r\n", maxsplit=1)
    return headers, body


def test_metrics_api_only_serves_numeric_journal_fields(monkeypatch, capsys):
    now = 1_800_000_000 * server.MICROS
    monkeypatch.setattr(server, "now_us", lambda: now)
    entries = [
        ("ollama.service", "Recipients include private@example.org and arbitrary text"),
        ("ollama.service", OPERATOR + "new prompt, n_ctx_slot = 16384, n_keep = 4, task.n_tokens = 2598"),
        ("ollama.service", OPERATOR + "forcing full prompt re-processing due to lack of cache data (likely due to SWA ...)"),
        ("ollama.service", OPERATOR + "cached n_tokens = 0, memory_seq_rm [0, end)"),
        ("ollama.service", OPERATOR + "cached n_tokens = 2570, memory_seq_rm [2570, end)"),
        ("ollama.service", SLOT + "prompt eval time = 9782.51 ms / 2711 tokens (3.61 ms per token, 277.13 tokens per second)"),
        ("ollama.service", SLOT + "eval time = 539.50 ms / 10 tokens (59.94 ms per token, 16.68 tokens per second)"),
        ("ollama.service", SLOT + "draft acceptance = 0.41667 (    5 accepted /    12 generated), mean len =  2.25"),
        ("ollama.service", GIN),
        ("ollama.service", GIN + " private@example.org arbitrary text"),
        ("ollama.service", GIN.replace('"/api/chat"', '"/api/chat?email=private@example.org"')),
        ("ollama.service", GIN.replace("127.0.0.1", "private@example.org")),
        ("ollama.service", GIN.replace("POST", "GET ")),
        ("ollama.service", SLOT + "eval time = arbitrary text private@example.org"),
        ("ollama.service", SLOT + "eval time = 1 ms / 1 tokens (1 ms per token, 1 tokens per second) private@example.org"),
        ("sidekick.service", TURN + "update_age=0.418s lock_wait=0.000s first_ollama_post=0.002s total=10.380s"),
        ("sidekick.service", "private@example.org arbitrary text " + TURN +
         "update_age=0.418s lock_wait=0.000s first_ollama_post=0.002s total=10.380s"),
        ("protonbridge.service", GIN),
    ]
    lines = [journal(now - 100 + i, message, unit) for i, (unit, message) in enumerate(entries)]
    metrics = server.Metrics()
    metrics.add_events(map(server.parse_journal_line, lines))
    metrics.add_events(map(server.parse_journal_line, lines))  # overlapping sudo windows
    headers, body = api_request(metrics)
    assert b"200 OK" in headers
    assert b"private@example.org" not in headers + body
    assert b"arbitrary text" not in headers + body
    assert not any(capsys.readouterr())
    data = json.loads(body)
    assert data["requests"] == [{
        "ts": now - 93, "prompt_tokens": 2598, "cached_tokens": 0, "full_reprocess": 1,
        "prompt_tps": 277.13, "generation_tps": 16.68, "draft_acceptance": 0.41667,
        "draft_mean_length": 2.25,
    }]
    assert data["cache"] == {"full": 1, "reused": 0, "uncached": 0}
    assert data["request_latency"] == [{"ts": now - 92, "request_seconds": 10.27}]
    assert data["turn_latency"] == [{"ts": now - 85, "turn_seconds": 10.380}]
    assert all(type(value) in {int, float} for event in metrics.events.values() for value in event.values())


@pytest.mark.parametrize(("duration", "seconds"), [
    ("1m2.5s", 62.5), ("3.25ms", 0.00325), ("500µs", 0.0005), ("17ns", 17e-9),
])
def test_parses_go_request_durations(duration, seconds):
    event = server.parse_journal_line(journal(1, GIN.replace("10.27s", duration)))
    assert event["request_seconds"] == pytest.approx(seconds)


def test_range_speed_summary_and_retention(monkeypatch):
    now = 1_800_000_000 * server.MICROS
    ts_old = now - 20 * 60 * server.MICROS
    monkeypatch.setattr(server, "now_us", lambda: now)
    metrics = server.Metrics()
    metrics.add_events([
        {"ts": ts_old, "pid": 1, "task": 1, "generation_tps": 10},
        {"ts": ts_old, "pid": 1, "task": 1, "cached_tokens": 5},
        {"ts": now, "pid": 2, "task": 1, "generation_tps": 30},
        {"ts": now - (server.DAY + 1) * server.MICROS, "turn_seconds": 100},
    ])
    _, short = api_request(metrics, "/api/metrics?minutes=15")
    _, long = api_request(metrics, "/api/metrics?minutes=60")
    assert json.loads(short)["speed"]["generation_tps"] == {"median": 30, "p90": 30}
    assert json.loads(long)["speed"]["generation_tps"] == {"median": 20, "p90": 28}
    assert json.loads(long)["cache"] == {"full": 0, "reused": 1, "uncached": 0}
    assert json.loads(long)["turn_latency"] == []


@pytest.mark.parametrize("line", [
    '{"ts": 123, "email": "private@example.org"}',
    '{"ts": 123, "request_seconds": "private@example.org"}',
    '{"ts": 123, "request_seconds": NaN}',
    '{"ts": 123, "request_seconds": true}',
    '{"ts": 123, "request_seconds": 1, "arbitrary": 2}',
    '{"ts": "private@example.org", "request_seconds": 1}',
])
def test_sudo_json_is_rechecked(line):
    assert server.read_numeric_event(line) is None
    assert server.read_numeric_event('{"ts":123,"request_seconds":1}') == {"ts": 123, "request_seconds": 1}


def test_loopback_and_http_validation():
    with pytest.raises(ValueError, match="only binds to 127.0.0.1"):
        server.Dashboard("0.0.0.0", 8765, server.Metrics())
    assert b"400 Bad Request" in api_request(server.Metrics(), host="example.org:8765")[0]
    assert b"400 Bad Request" in api_request(server.Metrics(), "/api/metrics?minutes=16")[0]


def test_installed_helper_shares_parser_and_emits_numeric_json(tmp_path):
    helper = Path(server.__file__).resolve().parents[2] / "deploy" / "app-tune"
    source = Path(server.__file__).read_text()
    get_parser = lambda text: text.split("NUMBER =", 1)[1].split("# End of shared journal parser.", 1)[0]
    assert get_parser(helper.read_text()) == get_parser(source)

    journal_fixture = tmp_path / "journal.jsonl"
    journal_fixture.write_text("\n".join([
        journal(123, GIN),
        journal(124, "private@example.org arbitrary text"),
        journal(125, GIN + " private@example.org arbitrary text"),
    ]) + "\n")
    journalctl = tmp_path / "journalctl"
    journalctl.write_text('#!/bin/sh\nexec /bin/cat "$TEST_JOURNAL"\n')
    journalctl.chmod(0o755)
    result = subprocess.run(
        ["/bin/bash", "-p", "-c",
         'source "$1"; export PATH="$2:$PATH" TEST_JOURNAL="$3"; show_metrics 15',
         "dashboard-test", str(helper), str(tmp_path), str(journal_fixture)],
        check=True, capture_output=True, text=True,
    )
    assert json.loads(result.stdout) == {"ts": 123, "request_seconds": 10.27}
    assert result.stderr == ""
