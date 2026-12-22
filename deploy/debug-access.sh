#!/bin/bash
# Debug access for dev: a periodic, root-written snapshot of Hausvogt's health,
# logs, settings, and database counts in /run/$APP-debug (readable by dev).
# Leaves out email content (bodies, subjects, summaries), secrets, links, and addresses.
#
#   sudo bash deploy/debug-access.sh on        # install the snapshot timer (every 5 minutes)
#   sudo bash deploy/debug-access.sh snapshot  # refresh now
#   sudo bash deploy/debug-access.sh off       # remove the timer and the snapshot
set -euo pipefail

if [[ -n "${APP:-}" ]]; then
    [[ "$APP" =~ ^[a-z][a-z0-9-]{1,30}$ ]] || { echo "Invalid APP name: $APP" >&2; exit 2; }
elif [[ -e /etc/sidekick/sidekick.env ]]; then
    APP=sidekick
else
    APP=hausvogt
fi

out="/run/$APP-debug"
bin="/usr/local/sbin/$APP-debug"
unit="/etc/systemd/system/$APP-debug"
env_file="/etc/$APP/$APP.env"
data="/var/lib/$APP"
vault="/var/lib/$APP-vault"
installed_file="/opt/$APP/INSTALLED"

[[ $EUID -eq 0 ]] || { echo "Run with sudo." >&2; exit 1; }

redact() {
    sed -E 's/[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}/<email>/g; s#(https?|webcals?|mailto):[^ "]*#<link>#g; s#bot[0-9]+:[A-Za-z0-9_-]+#bot<token>#g'
}

snapshot() {
    # Root-owned directory outside dev's home, so dev cannot redirect writes with symlinks.
    install -d -o root -g root -m 0755 "$out"
    local tmp
    tmp="$(mktemp -d "$out/.tmp.XXXXXXXX")"
    chmod 0755 "$tmp"
    {
        printf 'Snapshot: %s\nInstalled commit: %s\n\n' "$(date -Is)" "$(cat "$installed_file" 2>/dev/null || echo none)"
        for name in "$APP" ollama egress-proxy protonbridge "$APP-nft" syncthing; do
            printf '%-14s %s\n' "$name" "$(systemctl is-active "$name" 2>&1 || true)"
        done
        # Counts only: note names and text stay private.
        printf 'Notes vault: %s .md files\n' "$(find "$vault" -name '*.md' -not -path '*/.*' 2>/dev/null | wc -l)"
        printf '\nGPU: %s\n' "$(command -v nvidia-smi >/dev/null && nvidia-smi --query-gpu=memory.used,memory.total,utilization.gpu --format=csv,noheader 2>&1 || echo 'nvidia-smi not installed; see size_vram below')"
        printf 'Ollama loaded: %s\n' "$(curl -s --max-time 5 127.0.0.1:11434/api/ps 2>&1 | head -c 1500 || true)"
        printf 'Memory: %s\n' "$(free -h | awk '/Mem:/ {print $3 " used of " $2}')"
    } > "$tmp/status.txt" 2>&1
    { journalctl --namespace="$APP" --since=-24h --no-pager -o short-iso 2>&1 \
        | grep -v 'Opened tunnel' | tail -n 3000 | redact; } > "$tmp/logs.txt" || true

    python3 -I - "$env_file" "$data" "$tmp" "$APP" <<'PY' || echo "python step failed" >> "$tmp/status.txt"
import glob, imaplib, os, re, socket, sqlite3, ssl, sys
from urllib.parse import urlsplit

env_path, data, out, app = sys.argv[1:5]
SAFE = {"MODEL", "TZ", "NUM_CTX", "POLL_MINUTES", "MORNING_BRIEF", "EVENING_WRAP", "QUIET_HOURS",
        "IMAP_HOST", "IMAP_PORT", "OLLAMA_URL", "OUTLOOK_TENANT"}
env, lines = {}, []
for raw in open(env_path, encoding="utf-8", errors="replace"):
    line = raw.strip()
    if not line or line.startswith("#") or "=" not in line:
        continue
    key, value = line.split("=", 1)
    key, value = key.strip(), value.strip().strip("'\"")
    env[key] = value
    if key in SAFE:
        lines.append(f"{key}={value}")
    elif key == "CALENDAR_ICS_URLS":
        urls = [url.strip() for url in value.split(",") if url.strip()]
        hosts = sorted({str(urlsplit(url).hostname or f"<bad: starts {url[:8]!r}>") for url in urls})
        lines.append(f"{key}=<{len(urls)} links: {', '.join(hosts)}>")
    else:
        lines.append(f"{key}=<{'set' if value else 'empty'}>")
with open(os.path.join(out, "settings.txt"), "w") as f:
    f.write("Line order matters: a repeated key keeps its last value.\n" + "\n".join(lines) + "\n")

report = []
def section(title, rows):
    report.append(f"\n## {title}")
    report.extend(str(row) for row in rows)

try:
    db = sqlite3.connect(f"file:{data}/{app}.sqlite3?mode=ro", uri=True)
    tables = [row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    section("Row counts", [f"{t}: {db.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0]}" for t in tables])
    cols = {row[1] for row in db.execute("PRAGMA table_info(triage)")}
    group = [c for c in ("source", "category", "pushed", "filed", "ignored") if c in cols]
    section("Triage by " + ", ".join(group), db.execute(
        f"SELECT {', '.join(group)}, COUNT(*) FROM triage GROUP BY {', '.join(group)}").fetchall())
    section("Triage newest observed (local)", db.execute(
        "SELECT datetime(MAX(observed), 'unixepoch', 'localtime'), datetime(MIN(observed), 'unixepoch', 'localtime') FROM triage"))
    if "sent" in cols:
        section("Triage rows without a sent date", db.execute("SELECT COUNT(*) FROM triage WHERE sent IS NULL"))
    section("Pending approvals (tool, age hours)", db.execute(
        "SELECT tool, ROUND((strftime('%s','now') - created_at) / 3600.0, 1) FROM pending"))
    if "senders" in tables:
        section("Sender rules", db.execute("SELECT rule, COUNT(*) FROM senders GROUP BY rule"))
except Exception as exc:
    section("Database", [f"unavailable ({type(exc).__name__})"])

for path in glob.glob(f"{data}/email-*.json"):
    section(f"Mail checkpoint {os.path.basename(path)[:18]}", [open(path).read().strip()])

try:
    socket.setdefaulttimeout(20)
    imap = imaplib.IMAP4(env.get("IMAP_HOST", "127.0.0.1"), int(env.get("IMAP_PORT", "1143")))
    context = ssl.create_default_context()
    context.check_hostname, context.verify_mode = False, ssl.CERT_NONE  # Bridge's local self-signed cert.
    imap.starttls(context)
    imap.login(env["IMAP_USER"], env["IMAP_PASSWORD"])
    folders = []
    for entry in imap.list()[1]:
        match = re.match(rb'\((.*?)\) "[^"]*" (.+)$', entry or b"")
        if match:
            folders.append((match[1].lower(), match[2].decode("utf-8", "replace")))
    counts = []
    for flags, name in folders:
        status = imap.status(name, "(MESSAGES UNSEEN)")[1][0].decode("utf-8", "replace")
        label = re.sub(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", "<email>", name.strip('"'))
        counts.append(re.sub(r'^.*\(', "(", status) + "  " + label)
    section("Mail folders (messages, unseen)", counts)
    drafts = next((name for flags, name in folders if b"\\drafts" in flags), '"Drafts"')
    imap.select(drafts, readonly=True)
    uids = imap.uid("SEARCH", None, "ALL")[1][0].split()
    dates = []
    for uid in uids[-10:]:
        data_ = imap.uid("FETCH", uid, "(INTERNALDATE)")[1][0]
        found = re.search(rb'INTERNALDATE "([^"]+)"', data_ or b"")
        dates.append(found[1].decode() if found else "?")
    section(f"Drafts: {len(uids)} total; dates of the newest 10", dates)
    imap.logout()
except Exception as exc:
    section("Mailbox", [f"unavailable ({type(exc).__name__})"])

with open(os.path.join(out, "state.txt"), "w") as f:
    f.write("\n".join(report).lstrip() + "\n")
PY
    chmod 0644 "$tmp"/*
    mv -f "$tmp"/* "$out/"
    rmdir "$tmp"
}

case "${1:-}" in
    on)
        # Run a root-owned copy: the timer must not execute a file in dev's checkout.
        install -o root -g root -m 0755 "${BASH_SOURCE[0]}" "$bin"
        cat > "$unit.service" <<EOF
[Unit]
Description=Hausvogt debug snapshot for dev (no email content or secrets)

[Service]
Type=oneshot
ExecStart=$bin snapshot
EOF
        cat > "$unit.timer" <<EOF
[Unit]
Description=Refresh the Hausvogt debug snapshot

[Timer]
OnActiveSec=0
OnUnitActiveSec=5min

[Install]
WantedBy=timers.target
EOF
        systemctl daemon-reload
        systemctl enable --now "$APP-debug.timer"
        snapshot
        echo "Debug access on. Snapshot in $out, refreshed every 5 minutes."
        ;;
    off)
        systemctl disable --now "$APP-debug.timer" 2>/dev/null || true
        rm -f -- "$unit.service" "$unit.timer" "$bin"
        systemctl daemon-reload
        rm -rf -- "$out"
        echo "Debug access off. Snapshot removed."
        ;;
    snapshot) snapshot ;;
    *) echo "Usage: $0 on|off|snapshot" >&2; exit 2 ;;
esac
