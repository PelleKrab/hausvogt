#!/bin/bash
set -euo pipefail
umask 077

if [[ $(id -un) != dev ]]; then
    printf '%s\n' 'Run the dashboard as dev.' >&2
    exit 1
fi

dashboard_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
cache_dir="$HOME/.cache/hausvogt-dashboard"
pid_file="$cache_dir/dashboard.pid"
log_file="$cache_dir/dashboard.log"
ready='Hausvogt dashboard listening on 127.0.0.1:8765'
mkdir -p -- "$cache_dir"
exec 9>"$cache_dir/start.lock"
flock -x 9

dashboard_running() {
    local pid="$1"
    local -a args=()
    [[ "$pid" =~ ^[1-9][0-9]*$ && -O "/proc/$pid" ]] || return 1
    mapfile -d '' -t args 2>/dev/null < "/proc/$pid/cmdline" || return 1
    [[ "${args[0]:-}" == python3 && "${args[1]:-}" == "$dashboard_dir/server.py" ]]
}

pid=''
if [[ -f "$pid_file" ]]; then
    read -r pid < "$pid_file" || true
fi
if ! dashboard_running "$pid"; then
    nohup python3 "$dashboard_dir/server.py" </dev/null >"$log_file" 2>&1 9>&- &
    pid=$!
    for ((attempt = 0; attempt < 50; attempt++)); do
        if grep -Fxq -- "$ready" "$log_file"; then
            break
        fi
        kill -0 "$pid" 2>/dev/null || break
        sleep 0.1
    done
    if ! dashboard_running "$pid" || ! grep -Fxq -- "$ready" "$log_file"; then
        printf 'Dashboard did not start. See %s\n' "$log_file" >&2
        exit 1
    fi
    printf '%s\n' "$pid" > "$pid_file"
fi
printf 'Dashboard running (PID %s). Log: %s\n' "$pid" "$log_file"
printf '%s\n' 'ssh -N -L 8765:127.0.0.1:8765 dev@<server>'
