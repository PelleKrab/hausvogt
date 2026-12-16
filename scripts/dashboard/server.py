#!/usr/bin/env python3
"""Local, in-memory Hausvogt model metrics."""
import argparse
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import pwd
import re
import signal
import statistics
import subprocess
import threading
import time
from urllib.parse import parse_qs, urlsplit


def detect_app(explicit=None):
    if explicit:
        if not re.fullmatch(r"[a-z][a-z0-9-]{1,30}", explicit):
            raise ValueError(f"Invalid app name: {explicit!r}")
        return explicit
    env_app = os.environ.get("APP")
    if env_app:
        if not re.fullmatch(r"[a-z][a-z0-9-]{1,30}", env_app):
            raise ValueError(f"Invalid APP: {env_app!r}")
        return env_app
    for marker in ("/etc/sidekick/sidekick.env", "/etc/systemd/system/sidekick.service", "/usr/local/sbin/sidekick-tune"):
        if os.path.exists(marker):
            return "sidekick"
    return "hausvogt"


APP = detect_app()
APP_SERVICE = f"{APP}.service"


# This parser is also embedded in the installed root helper. Tests check both copies.
NUMBER = r"[0-9]{1,12}(?:\.[0-9]{1,12})?"
COUNT = r"[0-9]{1,12}"
SLOT = rf"slot +\S+: +id +{COUNT} \| task +(?P<task>{COUNT}) \| +"
TIMING = rf" *= +{NUMBER} ms / +{COUNT} tokens \( *{NUMBER} ms per token, +"
TASK_PATTERNS = tuple(
    re.compile(SLOT.replace(r"\S+", label) + expression, re.ASCII)
    for label, expression in (
        (r"print_timing", rf"prompt eval time{TIMING}(?P<prompt_tps>{NUMBER}) tokens per second\)"),
        (r"print_timing", rf"eval time{TIMING}(?P<generation_tps>{NUMBER}) tokens per second\)"),
        (r"print_timing", rf"draft acceptance = (?P<draft_acceptance>{NUMBER}) \( +{COUNT} accepted / +{COUNT} generated\), mean len = +(?P<draft_mean_length>{NUMBER})"),
        (r"operator\(\)", r"forcing full prompt re-processing due to lack of cache data(?: \(likely due to SWA[^()\r\n]*\))?"),
        (r"operator\(\)", rf"new prompt, n_ctx_slot = {COUNT}, n_keep = {COUNT}, task\.n_tokens = (?P<prompt_tokens>{COUNT})"),
        (r"operator\(\)", rf"cached n_tokens = (?P<cached_tokens>{COUNT}), memory_seq_rm \[{COUNT}, end\)"),
    )
)
DURATION_PART = re.compile(rf"({NUMBER})(ms|µs|μs|us|ns|h|m|s)", re.ASCII)
DURATION_SCALE = {"h": 3600, "m": 60, "s": 1, "ms": 1e-3, "µs": 1e-6,
                  "μs": 1e-6, "us": 1e-6, "ns": 1e-9}
GIN = re.compile(
    r'\[GIN\] [0-9]{4}/[0-9]{2}/[0-9]{2} - [0-9]{2}:[0-9]{2}:[0-9]{2} '
    r'\| +[0-9]{3} +\| +(?P<duration>[^ |]{1,80}) +\| +[0-9A-Fa-f:.]+ *\| POST +"/api/chat"',
    re.ASCII,
)
TURN = re.compile(
    rf"(?:[0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}} [0-9]{{2}}:[0-9]{{2}}:[0-9]{{2}},[0-9]{{3}} INFO )?"
    rf"Chat turn timing: update_age=(?:{NUMBER}s|n/a) lock_wait={NUMBER}s "
    rf"first_ollama_post=(?:{NUMBER}s|n/a) total=(?P<total>{NUMBER})s",
    re.ASCII,
)


def parse_journal_line(line):
    try:
        entry = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(entry, dict):
        return None
    message = entry.get("MESSAGE")
    timestamp = entry.get("__REALTIME_TIMESTAMP")
    unit = entry.get("_SYSTEMD_UNIT")
    if (not isinstance(message, str) or not isinstance(timestamp, str)
            or not re.fullmatch(r"[0-9]{1,18}", timestamp)):
        return None
    ts = int(timestamp)
    if unit == APP_SERVICE:
        match = TURN.fullmatch(message)
        if match:
            return {"ts": ts, "turn_seconds": float(match["total"])}
    if unit != "ollama.service":
        return None

    for pattern in TASK_PATTERNS:
        match = pattern.fullmatch(message)
        if match:
            pid = entry.get("_PID")
            if not isinstance(pid, str) or not re.fullmatch(COUNT, pid):
                pid = "0"
            event = {"ts": ts, "pid": int(pid), "task": int(match["task"])}
            for field, value in match.groupdict().items():
                if field != "task":
                    event[field] = int(value) if field.endswith("_tokens") else float(value)
            if len(event) == 3:
                event["full_reprocess"] = 1
            return event

    match = GIN.fullmatch(message)
    if match:
        duration = match["duration"]
        parts = list(DURATION_PART.finditer(duration))
        if "".join(part[0] for part in parts) == duration:
            return {"ts": ts, "request_seconds": sum(
                float(part[1]) * DURATION_SCALE[part[2]] for part in parts
            )}
    return None
# End of shared journal parser.


JOURNAL = ("journalctl", f"--namespace={APP}", "-u", "ollama", "-u", APP,
           "--output=json", "--no-pager")
TUNE = ("sudo", "-n", f"/usr/local/sbin/{APP}-tune")
UNITS = ("ollama", APP, "protonbridge", "signal", "egress-proxy", "model-gateway")
RAM_FIELDS = {"MemoryCurrent": "current", "MemoryPeak": "peak", "MemoryMax": "max"}
GPU_FIELDS = ("memory.used", "memory.total", "utilization.gpu", "temperature.gpu", "power.draw", "clocks.sm")
DAY = 24 * 60 * 60
MICROS = 1_000_000
RANGES = {15, 60, 360, 1440}
EVENT_FIELDS = (
    {"request_seconds"}, {"turn_seconds"}, {"pid", "task", "prompt_tps"},
    {"pid", "task", "generation_tps"}, {"pid", "task", "draft_acceptance", "draft_mean_length"},
    {"pid", "task", "full_reprocess"}, {"pid", "task", "prompt_tokens"},
    {"pid", "task", "cached_tokens"},
)


def now_us():
    return time.time_ns() // 1_000


def read_numeric_event(line):
    """Recheck sudo's JSON before allowing it into the metrics store."""
    try:
        event = json.loads(line)
    except (ValueError, RecursionError):
        return None
    if not isinstance(event, dict) or type(event.get("ts")) is not int:
        return None
    if event.keys() - {"ts"} not in EVENT_FIELDS:
        return None
    for value in event.values():
        if type(value) is int and 0 <= value < 10**18:
            continue
        if type(value) is float and math.isfinite(value) and 0 <= value < 10**18:
            continue
        return None
    return event


def speed_summary(requests, field):
    values = sorted(request[field] for request in requests if field in request)
    if not values:
        return {"median": None, "p90": None}
    p90 = values[0] if len(values) == 1 else statistics.quantiles(values, n=10, method="inclusive")[8]
    return {"median": statistics.median(values), "p90": p90}


class Metrics:
    def __init__(self):
        self.lock = threading.Lock()
        self.events = {}
        self.gpu = deque(maxlen=DAY // 2)
        self.ram = {}
        self.tuning = "n/a"
        self.journal_source = "waiting"
        self.stopping = threading.Event()
        self.journal_process = None

    def stop(self):
        with self.lock:
            self.stopping.set()
            if self.journal_process is not None:
                self.journal_process.terminate()

    def add_events(self, events):
        cutoff = now_us() - DAY * MICROS
        new_events = {
            tuple(sorted(event.items())): event
            for event in events if event is not None and event["ts"] >= cutoff
        }
        with self.lock:
            self.events.update(new_events)

    def prune(self, cutoff):
        self.events = {key: event for key, event in self.events.items() if event["ts"] >= cutoff}
        while self.gpu and self.gpu[0]["ts"] < cutoff:
            self.gpu.popleft()

    def snapshot(self, minutes):
        end = now_us()
        start = end - minutes * 60 * MICROS
        with self.lock:
            self.prune(end - DAY * MICROS)
            events = list(self.events.values())
            gpu = [point for point in self.gpu if point["ts"] >= start]
            ram, tuning, source = self.ram, self.tuning, self.journal_source

        tasks = {}
        completed = []
        request_latency = []
        turns = []
        for event in sorted(events, key=lambda event: event["ts"]):
            ts = event["ts"]
            if "task" in event:
                key = (event["pid"], event["task"])
                task = tasks.get(key)
                if task is None or ("prompt_tokens" in event and "prompt_tokens" in task):
                    if task is not None:
                        completed.append(task)
                    task = tasks[key] = {}
                task["ts"] = ts
                for field in event.keys() - {"ts", "pid", "task"}:
                    task.setdefault(field, event[field])
            elif ts >= start:
                if "request_seconds" in event:
                    request_latency.append(event)
                else:
                    turns.append(event)

        requests = sorted(
            (task for task in (*completed, *tasks.values()) if task["ts"] >= start
             and ("prompt_tps" in task or "generation_tps" in task)),
            key=lambda task: task["ts"],
        )
        cache_requests = [task for task in requests if "cached_tokens" in task or "full_reprocess" in task]
        full = sum("full_reprocess" in task for task in cache_requests)
        reused = sum("full_reprocess" not in task and task.get("cached_tokens", 0) > 0
                     for task in cache_requests)
        # Return a bounded selection while keeping every two-second sample in memory.
        step = max(1, math.ceil(len(gpu) / 900))
        return {
            "app": APP,
            "start": start, "end": end, "journal_source": source, "requests": requests,
            "speed": {field: speed_summary(requests, field) for field in ("generation_tps", "prompt_tps")},
            "cache": {"full": full, "reused": reused, "uncached": len(cache_requests) - full - reused},
            "request_latency": request_latency, "turn_latency": turns,
            "gpu": gpu[::-step][::-1], "ram": ram, "tuning": tuning,
        }


def command_output(command, timeout=5):
    try:
        result = subprocess.run(
            command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            stdin=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace", timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout if result.returncode == 0 else None


def journal_readable():
    # Some systemd versions exit successfully with no records when access is denied.
    return bool(command_output((*JOURNAL, "--lines=1", "--output-fields=__REALTIME_TIMESTAMP")))


def follow_journal(metrics, minutes):
    try:
        with metrics.lock:
            if metrics.stopping.is_set():
                return
            process = subprocess.Popen(
                (*JOURNAL, "--output-fields=MESSAGE,_SYSTEMD_UNIT,_PID", "--no-tail",
                 f"--since={minutes} minutes ago", "--follow"),
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                text=True, encoding="utf-8", errors="replace",
            )
            metrics.journal_process = process
        with process:
            for event in map(parse_journal_line, process.stdout):
                if event is not None:
                    metrics.add_events((event,))
    except OSError:
        pass
    finally:
        with metrics.lock:
            metrics.journal_process = None


def collect_journal(metrics):
    last_read = None
    while not metrics.stopping.is_set():
        minutes = 1440 if last_read is None else min(1440, math.ceil((time.monotonic() - last_read) / 60) + 2)
        if journal_readable():
            with metrics.lock:
                metrics.journal_source = "direct"
            follow_journal(metrics, minutes)
            # The stream can fail during backfill. Ask sudo for the full window
            # on the first fallback to fill any gaps.
            minutes = 1440
        for _ in range(6):
            if metrics.stopping.is_set():
                return
            started = time.monotonic()
            output = command_output((*TUNE, "metrics", str(minutes)), timeout=60)
            with metrics.lock:
                metrics.journal_source = "sudo" if output is not None else "unavailable"
            if output is not None:
                metrics.add_events(read_numeric_event(line) for line in output.splitlines())
                last_read = started
            if metrics.stopping.wait(max(0, 10 - (time.monotonic() - started))):
                return
            minutes = 1440 if last_read is None else min(1440, math.ceil((time.monotonic() - last_read) / 60) + 2)


def collect_gpu(metrics):
    while not metrics.stopping.is_set():
        started = time.monotonic()
        output = command_output(("nvidia-smi", f"--query-gpu={','.join(GPU_FIELDS)}",
                                 "--format=csv,noheader,nounits"), timeout=2)
        point = {"ts": now_us()}
        if output:
            for field, value in zip(GPU_FIELDS, output.splitlines()[0].split(",")):
                value = value.strip()
                if re.fullmatch(NUMBER, value):
                    point[field] = float(value)
        if len(point) > 1:
            with metrics.lock:
                metrics.gpu.append(point)
        metrics.stopping.wait(max(0, 2 - (time.monotonic() - started)))


def collect_services(metrics):
    while not metrics.stopping.is_set():
        ram = {}
        for unit in UNITS:
            output = command_output(("systemctl", "show", f"{unit}.service",
                                     *(f"-p{field}" for field in RAM_FIELDS)))
            values = {}
            for line in (output or "").splitlines():
                field, _, value = line.partition("=")
                if field in RAM_FIELDS and (value == "infinity" or re.fullmatch(r"[0-9]{1,20}", value)):
                    values[RAM_FIELDS[field]] = None if value == "infinity" else int(value)
            ram[unit] = values
        tuning = command_output((*TUNE, "status"))
        with metrics.lock:
            metrics.ram = ram
            metrics.tuning = tuning.strip() if tuning and tuning.strip() else "n/a"
            metrics.prune(now_us() - DAY * MICROS)
        metrics.stopping.wait(10)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        # URLs and headers can contain arbitrary text.
        pass

    def respond(self, body, content_type, status=200):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        # Reject cross-origin browser DNS rebinding against the local listener.
        port = self.server.server_port
        if self.headers.get("Host") not in {f"localhost:{port}", f"127.0.0.1:{port}"}:
            self.respond(b"Invalid host\n", "text/plain", 400)
            return
        try:
            url = urlsplit(self.path)
        except ValueError:
            self.respond(b"Invalid URL\n", "text/plain", 400)
            return
        if url.path == "/api/metrics":
            ranges = parse_qs(url.query).get("minutes", ["15"])
            allowed = {str(minutes) for minutes in RANGES}
            if len(ranges) != 1 or ranges[0] not in allowed:
                self.respond(b"Invalid range\n", "text/plain", 400)
                return
            data = self.server.metrics.snapshot(int(ranges[0]))
            self.respond(json.dumps(data, allow_nan=False, separators=(",", ":")).encode(),
                         "application/json")
        elif url.path == "/":
            self.respond(self.server.page, "text/html; charset=utf-8")
        else:
            self.respond(b"Not found\n", "text/plain", 404)


class Dashboard(ThreadingHTTPServer):
    def __init__(self, host, port, metrics):
        if host != "127.0.0.1":
            raise ValueError("The dashboard only binds to 127.0.0.1")
        self.metrics = metrics
        self.page = Path(__file__).with_name("index.html").read_bytes()
        super().__init__((host, port), Handler)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1", choices=["127.0.0.1"])
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    if pwd.getpwuid(os.geteuid()).pw_name != "dev":
        parser.error("Run the dashboard as dev.")
    metrics = Metrics()

    def interrupt(*_):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, interrupt)
    with Dashboard(args.host, args.port, metrics) as server:
        journal = threading.Thread(target=collect_journal, args=(metrics,), daemon=True)
        journal.start()
        try:
            for collect in (collect_gpu, collect_services):
                threading.Thread(target=collect, args=(metrics,), daemon=True).start()
            print(f"Hausvogt dashboard listening on 127.0.0.1:{server.server_port}", flush=True)
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            metrics.stop()
            journal.join(timeout=2)


if __name__ == "__main__":
    main()
