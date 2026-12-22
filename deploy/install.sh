#!/bin/bash
set -euo pipefail

usage() {
    cat <<EOF
Usage: $0 [--app-name NAME] [--driver] [--bridge] [--signal] [--flux] [--syncthing] [--workspace] [--model-gateway] [--bench-model NAME:TAG] [--dev-tuning|--no-dev-tuning] [--lockdown-dev] [--yes]

Options:
  --app-name NAME Application/service name (default: sidekick if /etc/sidekick/sidekick.env exists, else hausvogt)
  --driver        Install nvidia-driver-580 via apt-get
  --bridge        Download, verify, and install Proton Mail Bridge + pass/GPG setup
  --signal        Install a JRE and signal-cli and the sandboxed signal-cli daemon
  --flux          Build CUDA sd-server and download checksum-verified FLUX weights
  --syncthing     Install Syncthing to sync the notes vault with your devices
  --workspace     Install the isolated workspace for text files and web reading
  --model-gateway Start the chat-only gateway for dev (10 hours by default)
  --bench-model M Also download and verify Ollama model M (e.g. qwen4:35b-a3b) for benchmarking;
                  with --model-gateway, the gateway also allows chat with it. Hausvogt keeps gemma4:26b.
  --dev-tuning    Allow dev to run the restricted model tuning helper without a password
  --no-dev-tuning Revoke passwordless access to the tuning helper
  --lockdown-dev  Remove dev from docker/adm, update Docker apt source, and configure rootless Docker
  --yes           Skip interactive confirmation prompt
  -h, --help      Show this help message
EOF
}

run_lockdown_dev() {
    local assume_yes="$1"
    local reply docker_source docker_dir grp
    local dev_uid dev_home runtime_dir dbus_addr docker_sock apparmor_profile
    local -a docker_pkgs=(
        docker-ce
        docker-ce-cli
        containerd.io
        docker-ce-rootless-extras
        docker-buildx-plugin
        docker-compose-plugin
    )

    if ! "$assume_yes"; then
        printf "Type 'yes' to remove dev from docker/adm and configure rootless Docker: "
        read -r reply
        if [[ "$reply" != "yes" ]]; then
            printf 'Aborted.\n' >&2
            exit 1
        fi
    fi

    # 1. Re-enable Docker's apt source for resolute (fallback to plucky if not yet published) and upgrade Docker.
    docker_dir=/etc/apt/sources.list.d
    docker_source=""
    if [[ -f "$docker_dir/docker.list" ]]; then
        docker_source="$docker_dir/docker.list"
    elif [[ -f "$docker_dir/docker.sources" ]]; then
        docker_source="$docker_dir/docker.sources"
    elif [[ -f "$docker_dir/docker.list.disabled" ]]; then
        mv -- "$docker_dir/docker.list.disabled" "$docker_dir/docker.list"
        docker_source="$docker_dir/docker.list"
    elif [[ -f "$docker_dir/docker.sources.disabled" ]]; then
        mv -- "$docker_dir/docker.sources.disabled" "$docker_dir/docker.sources"
        docker_source="$docker_dir/docker.sources"
    else
        docker_source="$(grep -rlE 'download\.docker\.com/linux/ubuntu' "$docker_dir" 2>/dev/null | head -n 1 || true)"
        if [[ "$docker_source" == *.disabled ]]; then
            mv -- "$docker_source" "${docker_source%.disabled}"
            docker_source="${docker_source%.disabled}"
        fi
    fi

    if [[ -n "$docker_source" && -f "$docker_source" ]]; then
        cp -p -- "$docker_source" "${docker_source}.bak"
        if [[ "$docker_source" == *.sources ]]; then
            sed -E -i 's/^[[:space:]]*Enabled:[[:space:]]*(no|false)[[:space:]]*$/Enabled: yes/I' "$docker_source"
            if grep -qE '^[[:space:]]*Suites:.*\bplucky\b' "$docker_source"; then
                sed -E -i '/^[[:space:]]*Suites:/s/\bplucky\b/resolute/g' "$docker_source"
                if ! apt-get update >/dev/null 2>&1; then
                    printf 'WARNING: Docker apt repository for resolute is not yet published; keeping plucky.\n' >&2
                    sed -E -i '/^[[:space:]]*Suites:/s/\bresolute\b/plucky/g' "$docker_source"
                    apt-get update
                fi
            else
                apt-get update
            fi
        else
            sed -E -i 's~^#[[:space:]]*(deb[[:space:]].*download\.docker\.com/linux/ubuntu)~\1~' "$docker_source"
            if grep -qE 'download\.docker\.com/linux/ubuntu[[:space:]]+plucky([[:space:]]|$)' "$docker_source"; then
                sed -E -i 's~(download\.docker\.com/linux/ubuntu[[:space:]]+)plucky([[:space:]]|$)~\1resolute\2~' "$docker_source"
                if ! apt-get update >/dev/null 2>&1; then
                    printf 'WARNING: Docker apt repository for resolute is not yet published; keeping plucky.\n' >&2
                    sed -E -i 's~(download\.docker\.com/linux/ubuntu[[:space:]]+)resolute([[:space:]]|$)~\1plucky\2~' "$docker_source"
                    apt-get update
                fi
            else
                apt-get update
            fi
        fi
        apt-get install -y "${docker_pkgs[@]}"
    else
        printf 'WARNING: No Docker apt source found under %s; skipping Docker package upgrade.\n' "$docker_dir" >&2
        apt-get update
    fi

    # 2. Install uidmap for rootless newuidmap/newgidmap.
    apt-get install -y uidmap

    # 3. Install AppArmor profile for rootlesskit instead of disabling userns restriction globally.
    # Ubuntu 24.04+ ships /etc/apparmor.d/rootlesskit for the same binary; a second profile for that
    # path makes the kernel refuse to exec it, so ours is only added (and kept) when none exists.
    apparmor_profile=/etc/apparmor.d/usr.bin.rootlesskit
    install -d -o root -g root -m 0755 /etc/apparmor.d
    if grep -lsE '^[^#]*/usr/bin/rootlesskit' /etc/apparmor.d/* | grep -qvx "$apparmor_profile"; then
        if [[ -f "$apparmor_profile" ]]; then
            command -v apparmor_parser >/dev/null 2>&1 && apparmor_parser -R "$apparmor_profile" || true
            rm -f -- "$apparmor_profile"
        fi
    else
    cat > "$apparmor_profile" <<'EOF'
abi <abi/4.0>,
include <tunables/global>

/usr/bin/rootlesskit flags=(unconfined) {
  userns,

  # Site-specific additions and overrides. See local/README for details.
  include if exists <local/usr.bin.rootlesskit>
}
EOF
    chmod 0644 "$apparmor_profile"
    chown root:root "$apparmor_profile"
    if command -v apparmor_parser >/dev/null 2>&1; then
        apparmor_parser -r "$apparmor_profile"
    fi
    fi

    # 4. Remove dev from docker and adm groups (idempotent).
    for grp in docker adm; do
        if id -nG dev 2>/dev/null | tr ' ' '\n' | grep -qx "$grp"; then
            gpasswd -d dev "$grp"
        fi
    done

    # 5. Configure rootless Docker for dev.
    dev_uid="$(id -u dev)"
    dev_home="$(getent passwd dev | cut -d: -f6)"
    runtime_dir="/run/user/$dev_uid"
    dbus_addr="unix:path=$runtime_dir/bus"
    docker_sock="$runtime_dir/docker.sock"

    # dev cannot reopen root's pipe through /dev/stdin, so tee reads the inherited descriptor instead.
    runuser -u dev -- install -d -m 0700 "$dev_home/.config/environment.d"
    printf 'DOCKER_HOST=unix://%s\n' "$docker_sock" | \
        runuser -u dev -- tee "$dev_home/.config/environment.d/docker.conf" >/dev/null

    if [[ -S "$runtime_dir/bus" ]] && runuser -l dev -c \
        "XDG_RUNTIME_DIR='$runtime_dir' DBUS_SESSION_BUS_ADDRESS='$dbus_addr' bash -c 'set -euo pipefail; [[ -f ~/.config/systemd/user/docker.service ]] || dockerd-rootless-setuptool.sh install; systemctl --user enable --now docker'"; then
        printf 'Configured rootless Docker for dev.\n'
    else
        cat <<EOF
Could not configure rootless Docker via runuser; run these commands as dev:
  dockerd-rootless-setuptool.sh install
  systemctl --user enable --now docker
  mkdir -p ~/.config/environment.d
  printf 'DOCKER_HOST=unix://%s\n' "$docker_sock" > ~/.config/environment.d/docker.conf
EOF
    fi

    # 6. Print Kurtosis note and list any existing rootful kurtosis-* containers/volumes without deleting them.
    printf '\nKurtosis note:\n'
    printf '  Any running kurtosis-* containers belong to the rootful Docker daemon.\n'
    printf '  After lockdown, run as dev against rootless Docker: kurtosis engine restart\n'
    printf '  Then recreate any needed enclaves.\n'
    printf '  Old rootful containers/volumes can be removed with: sudo docker rm -f ... / sudo docker volume rm ...\n'
    if command -v docker >/dev/null 2>&1; then
        printf '  Existing rootful kurtosis-* containers:\n'
        docker ps -a --filter 'name=kurtosis-' 2>/dev/null || printf '    (unable to query rootful docker daemon)\n'
        printf '  Existing rootful kurtosis-* volumes:\n'
        docker volume ls --filter 'name=kurtosis-' 2>/dev/null || printf '    (unable to query rootful docker daemon)\n'
    fi

    # 7. Remind about session logout/reboot and open sudo sessions.
    printf '\nIMPORTANT:\n'
    printf '  dev must log out and back in (or reboot) for group removal (docker, adm) to take effect.\n'
    printf '  Any open or cached sudo session for dev still bypasses isolation.\n'
}

app_name=""
install_driver=false
install_bridge=false
install_signal=false
install_flux=false
install_syncthing=false
install_workspace=false
start_model_gateway=false
bench_model=""
dev_tuning=keep
lockdown_dev=false
assume_yes=false

while (( $# > 0 )); do
    case "$1" in
        --app-name)
            shift
            [[ "${1:-}" =~ ^[a-z][a-z0-9-]{1,30}$ ]] ||
                { printf -- '--app-name must match ^[a-z][a-z0-9-]{1,30}$\n' >&2; exit 2; }
            app_name="$1" ;;
        --driver) install_driver=true ;;
        --bridge) install_bridge=true ;;
        --signal) install_signal=true ;;
        --flux) install_flux=true ;;
        --syncthing) install_syncthing=true ;;
        --workspace) install_workspace=true ;;
        --model-gateway) start_model_gateway=true ;;
        --bench-model)
            shift
            [[ "${1:-}" =~ ^[a-z0-9][a-z0-9._-]{0,63}:[a-z0-9][a-z0-9._-]{0,63}$ ]] ||
                { printf -- '--bench-model needs an Ollama library name like qwen4:35b-a3b\n' >&2; exit 2; }
            bench_model="$1" ;;
        --dev-tuning) dev_tuning=enable ;;
        --no-dev-tuning) dev_tuning=disable ;;
        --lockdown-dev) lockdown_dev=true ;;
        --yes|-y) assume_yes=true ;;
        -h|--help) usage; exit 0 ;;
        *) usage >&2; exit 2 ;;
    esac
    shift
done

if (( EUID != 0 )); then
    printf 'Run this installer with sudo from a trusted checkout.\n' >&2
    exit 1
fi

export PATH=/usr/sbin:/usr/bin:/sbin:/bin
umask 077

if "$lockdown_dev"; then
    if [[ "$dev_tuning" != keep ]]; then
        printf 'Run the tuning opt-in or opt-out separately from --lockdown-dev.\n' >&2
        exit 2
    fi
    run_lockdown_dev "$assume_yes"
    exit 0
fi
repo="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
if [[ -n "$app_name" ]]; then
    APP="$app_name"
elif [[ -e /etc/sidekick/sidekick.env ]]; then
    APP=sidekick
else
    APP=hausvogt
fi
legacy_env=""
if [[ "$APP" == sidekick ]]; then
    legacy_env='"LOW_FOLDER=Folders/Sidekick Low" NOTES_FOLDER=Sidekick '
fi
render_template() (
    local src="$1" dst="$2" mode="${3:-0644}" tmp
    tmp=$(mktemp "${dst%/*}/.${APP}-render.XXXXXXXX")
    trap 'rm -f -- "$tmp"' EXIT
    sed -e "s|@APP@|$APP|g" -e "s|@LEGACY_ENV@|$legacy_env|g" -- "$src" > "$tmp"
    chown root:root -- "$tmp"
    chmod "$mode" -- "$tmp"
    mv -Tf -- "$tmp" "$dst"
)
app_dir="/opt/$APP"
ollama_dir=/opt/ollama
ollama_state=/var/lib/ollama
bridge_state=/var/lib/protonbridge

# Restart Ollama only when its binary, unit or drop-ins change, so an install that only adds
# something else (such as --signal) does not interrupt a running model or benchmark.
ollama_fingerprint() {
    cat -- "$ollama_dir/bin/ollama" /etc/systemd/system/ollama.service \
        /etc/systemd/system/ollama.service.d/*.conf 2>/dev/null | sha256sum || true
}
ollama_before="$(ollama_fingerprint)"
config_dir="/etc/$APP"
config_file="$config_dir/$APP.env"
installed_file="$app_dir/INSTALLED"
uv=/usr/local/bin/uv
nologin=/usr/sbin/nologin
ollama_version="${OLLAMA_VERSION:-0.40.21}"
ollama_release_url="${OLLAMA_RELEASE_URL:-https://github.com/ollama/ollama/releases/download/v${ollama_version}}"
ollama_registry_url="${OLLAMA_REGISTRY_URL:-https://registry.ollama.ai/v2/library}"
ollama_models_src="${OLLAMA_MODELS_SRC:-/home/dev/gpu-lab/models}"
bridge_deb_url="${PROTON_BRIDGE_DEB_URL:-https://proton.me/download/bridge/protonmail-bridge_amd64.deb}"
signal_state=/var/lib/signal
vault="/var/lib/$APP-vault"
# Signal rejects old clients (error 499), so keep this current. The checksum is of the release
# tarball whose GPG signature checked out against AsamK's key FA10826A74907F9EC6BBB7FC2BA2CD21B5B09570.
signal_cli_version="${SIGNAL_CLI_VERSION:-0.14.11}"
signal_cli_sha256="${SIGNAL_CLI_SHA256:-8653c5eb2b6ca7ba7561a198142b5534b7aa082460e4080afa2968948d969c77}"
signal_cli_url="${SIGNAL_CLI_URL:-https://github.com/AsamK/signal-cli/releases/download/v${signal_cli_version}/signal-cli-${signal_cli_version}.tar.gz}"
bridge_key_url="https://proton.me/download/bridge/bridge_pubkey.gpg"
bridge_pol_url="https://proton.me/download/bridge/bridge.pol"
bridge_key_id="E2C75D68E6234B07"

# Never run git as root on a checkout another user owns: its .git/config can set
# hooks or core.fsmonitor that execute commands, and git would rewrite .git/index
# as root. Run read-only git commands as the checkout's owner instead.
repo_owner="$(stat -c %U -- "$repo")"
git_repo() {
    runuser -u "$repo_owner" -- env -i PATH=/usr/bin:/bin HOME=/nonexistent \
        GIT_CONFIG_NOSYSTEM=1 GIT_OPTIONAL_LOCKS=0 \
        git --no-pager -c core.fsmonitor=false -c core.hooksPath=/dev/null -C "$repo" "$@"
}

if git_repo rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    current_commit="$(git_repo rev-parse HEAD)"
    # Start with a fixed line: secret scanners treat the first word after a sudo "Password:" prompt
    # as the password, so a pasted transcript would otherwise lose (and flag) the commit line.
    printf '\n== Hausvogt installer ==\n'
    printf 'Checkout commit: %s\n' "$(git_repo log -1 --oneline)"
    if [[ -f "$installed_file" && ! -L "$installed_file" ]]; then
        last_commit="$(tr -d '[:space:]' < "$installed_file")"
        if [[ -n "$last_commit" && "$last_commit" != "$current_commit" ]]; then
            printf 'Changes since last installed commit (%s):\n' "$last_commit"
            git_repo log --oneline "${last_commit}..HEAD" 2>/dev/null || \
                printf '  (unable to diff from %s; history may have been rewritten)\n' "$last_commit"
        elif [[ "$last_commit" == "$current_commit" ]]; then
            printf 'Same commit as currently installed (%s).\n' "$current_commit"
        fi
    else
        printf 'No previous install record at %s.\n' "$installed_file"
    fi
    dirty_status="$(git_repo status --short)"
    if [[ -n "$dirty_status" ]]; then
        printf 'WARNING: checkout has uncommitted changes:\n%s\n' "$dirty_status"
    fi
else
    current_commit="unknown"
    printf 'WARNING: %s is not a git checkout.\n' "$repo"
fi

if ! "$assume_yes"; then
    printf "Type 'yes' to continue installing this checkout: "
    read -r reply
    if [[ "$reply" != "yes" ]]; then
        printf 'Aborted.\n' >&2
        exit 1
    fi
fi

root_owned_path() {
    local owner mode
    [[ ! -L "$1" ]] && read -r owner mode < <(stat -c '%u %a' -- "$1") &&
        [[ "$owner" == 0 ]] && (( (8#$mode & 8#022) == 0 ))
}

tuning_sudoers="/etc/sudoers.d/$APP-tune"
if [[ "$dev_tuning" == disable && ( -e /etc/sudoers.d || -L /etc/sudoers.d ) ]]; then
    if ! (root_owned_path /etc && root_owned_path /etc/sudoers.d && [[ -d /etc/sudoers.d ]]); then
        printf 'Unsafe sudoers directory.\n' >&2
        exit 1
    fi
    rm -f -- "$tuning_sudoers"
fi

if ! (root_owned_path / && root_owned_path /usr && root_owned_path /usr/local &&
    root_owned_path /usr/local/bin && root_owned_path "$uv" && [[ -f "$uv" && -x "$uv" ]]); then
    cat >&2 <<'EOF'
Hausvogt requires a root-owned, executable regular file at /usr/local/bin/uv.
The file and its parent directories must have no symlinks or group/world write access.
In a private root directory, download the matching uv archive and its published
.sha256 file from https://github.com/astral-sh/uv/releases. Run
  sha256sum -c <archive>.sha256
After verification succeeds, extract the archive and run as root
  install -o root -g root -m 0755 -T <extracted-dir>/uv /usr/local/bin/uv
See docs/SECURITY.md for the full procedure, then rerun the installer.
EOF
    exit 1
fi

if "$install_driver"; then
    apt-get update
    apt-get install -y nvidia-driver-580
    printf 'Reboot after installation to load the NVIDIA driver.\n'
fi

ensure_system_user() {
    local name="$1" home="$2" shell="$3"
    local uid gid expected_gid home_dir actual_shell
    getent group "$name" >/dev/null || groupadd --system "$name"
    if ! getent passwd "$name" >/dev/null; then
        useradd --system --gid "$name" --home-dir "$home" --no-create-home --shell "$shell" "$name"
    fi
    IFS=: read -r _ _ uid gid _ home_dir actual_shell < <(getent passwd "$name")
    IFS=: read -r _ _ expected_gid _ < <(getent group "$name")
    if (( uid == 0 || uid >= 1000 || expected_gid == 0 )) || [[ "$gid" != "$expected_gid" ||
        "$(id -G "$name")" != "$gid" || "$home_dir" != "$home" || "$actual_shell" != "$shell" ]]; then
        printf 'Existing %s account must be a system account with only its dedicated group, %s and %s.\n' \
            "$name" "$home" "$shell" >&2
        exit 1
    fi
}

ensure_system_user "$APP" /nonexistent "$nologin"
ensure_system_user ollama /nonexistent "$nologin"
ensure_system_user protonbridge /nonexistent "$nologin"
# $APP-nft.conf names signal, so the account must exist even without --signal.
ensure_system_user signal /var/lib/signal "$nologin"
# $APP-nft.conf names syncthing, so the account must exist even without --syncthing.
ensure_system_user syncthing /var/lib/syncthing "$nologin"
# $APP-nft.conf names modelgw (the optional test gateway).
ensure_system_user modelgw /nonexistent "$nologin"
# The firewall names flux even on installs without image weights.
ensure_system_user flux /nonexistent "$nologin"

if ! root_owned_path /opt || { [[ -e "$app_dir" || -L "$app_dir" ]] &&
    ! { [[ -d "$app_dir" ]] && root_owned_path "$app_dir"; }; }; then
    printf 'Expected root-owned directories without symlinks or group/world write access at /opt and %s.\n' "$app_dir" >&2
    exit 1
fi
install -d -o root -g root -m 0755 "$app_dir"
exec 9>"$app_dir/.install.lock"
flock 9
if "$install_flux"; then
    exec 8>/run/$APP-image.lock
    flock 8
    source "$repo/deploy/install-flux.sh"
    install_flux_assets
fi
install -d -o root -g root -m 0700 "$config_dir"
if [[ -L "$config_file" || ( -e "$config_file" && ! -f "$config_file" ) ]]; then
    printf 'Expected a regular file at %s.\n' "$config_file" >&2
    exit 1
fi
if [[ ! -e "$config_file" ]]; then
    install -o root -g root -m 0600 "$repo/.env.example" "$config_file"
fi
chown root:root "$config_file"
chmod 0600 "$config_file"
render_template "$repo/deploy/app-nft.conf" "$config_dir/$APP-nft.conf" 0644
egress_file="$config_dir/egress.env"
if [[ -L "$egress_file" || ( -e "$egress_file" && ! -f "$egress_file" ) ]]; then
    printf 'Expected a regular file at %s.\n' "$egress_file" >&2
    exit 1
fi
if [[ ! -e "$egress_file" ]]; then
    printf '%s\n' '# Extra HTTPS hosts Hausvogt may reach, separated by commas, such as the' \
        '# servers in CALENDAR_ICS_URLS. Restart egress-proxy.service after editing.' \
        'EGRESS_EXTRA_HOSTS=' > "$egress_file"
fi
chown root:root "$egress_file"
chmod 0600 "$egress_file"

workspace_enabled=false
if "$install_workspace" || [[ -f "/etc/systemd/system/$APP-workspace.socket" ]]; then
    workspace_enabled=true
    workspace_state="/var/lib/$APP-workspace"
    workspace_config="$config_dir/workspace.env"
    ensure_system_user "$APP-ws" /nonexistent "$nologin"
    if [[ -e "$workspace_state" || -L "$workspace_state" ]] &&
        ! { [[ -d "$workspace_state" ]] && root_owned_path "$workspace_state"; }; then
        printf 'Expected a root-owned directory without symlinks or group/world write access at %s.\n' "$workspace_state" >&2
        exit 1
    fi
    for path in "$workspace_state/files" "$config_dir/workspace-nft.d"; do
        if [[ -L "$path" || ( -e "$path" && ! -d "$path" ) ]]; then
            printf 'Expected a real directory at %s.\n' "$path" >&2
            exit 1
        fi
    done
    if [[ -L "$workspace_config" || ( -e "$workspace_config" && ! -f "$workspace_config" ) ]]; then
        printf 'Expected a regular file at %s.\n' "$workspace_config" >&2
        exit 1
    fi
    command -v setfacl >/dev/null || apt-get install -y acl
    install -d -o root -g "$APP-ws" -m 0750 "$workspace_state"
    setfacl -m "u:$APP:--x" "$workspace_state"
    install -d -o "$APP-ws" -g "$APP-ws" -m 0700 "$workspace_state/files"
    install -d -o root -g root -m 0700 "$config_dir/workspace-nft.d"
    render_template "$repo/deploy/workspace-nft.conf" "$config_dir/workspace-nft.d/workspace.conf" 0600
    if [[ ! -e "$workspace_config" ]]; then
        printf '%s\n' '# Comma-separated public HTTPS hostnames. Empty disables workspace web fetch.' \
            'WORKSPACE_WEB_HOSTS=' > "$workspace_config"
    fi
    chown root:root "$workspace_config"
    chmod 0600 "$workspace_config"
fi

# Install pinned Ollama release system-wide into root-owned /opt/ollama.
if [[ -e "$ollama_dir" || -L "$ollama_dir" ]] &&
    ! { [[ -d "$ollama_dir" ]] && root_owned_path "$ollama_dir"; }; then
    printf 'Expected root-owned directory without symlinks or group/world write access at %s.\n' "$ollama_dir" >&2
    exit 1
fi
install -d -o root -g root -m 0755 "$ollama_dir"
if [[ -x "$ollama_dir/bin/ollama" ]] && env -i HOME=/nonexistent OLLAMA_HOST=127.0.0.1:1 \
    "$ollama_dir/bin/ollama" --version 2>&1 | grep -qx "Warning: client version is $ollama_version"; then
    printf 'Ollama %s already installed; skipping download.\n' "$ollama_version"
else
ollama_dl="$(mktemp -d)"
ollama_stage="$(mktemp -d "$ollama_dir/staging.XXXXXXXX")"
trap 'rm -rf -- "$ollama_dl" "$ollama_stage"' EXIT
ollama_archive="ollama-linux-amd64.tar.zst"
printf 'Downloading Ollama (about 1.7 GB)...\n'
curl --proto '=https' -fL --progress-bar -o "$ollama_dl/$ollama_archive" "$ollama_release_url/$ollama_archive"
curl --proto '=https' -fLsS -o "$ollama_dl/sha256sum.txt" "$ollama_release_url/sha256sum.txt"
expected_ollama_sha256="$(awk -v f="$ollama_archive" '$2 == f || $2 == ("./" f) {print $1; exit}' "$ollama_dl/sha256sum.txt")"
if [[ ! "$expected_ollama_sha256" =~ ^[0-9a-f]{64}$ ]]; then
    printf 'Missing or invalid sha256 entry for %s in sha256sum.txt.\n' "$ollama_archive" >&2
    exit 1
fi
printf '%s  %s\n' "$expected_ollama_sha256" "$ollama_dl/$ollama_archive" | sha256sum -c -
tar --zstd -xf "$ollama_dl/$ollama_archive" -C "$ollama_stage"
bad_ollama_file="$(find "$ollama_stage" ! -type d ! -type f ! -type l -print -quit)"
if [[ -n "$bad_ollama_file" ]]; then
    printf 'Ollama staging must contain only regular files, directories, or relative symlinks. Found %s.\n' \
        "$bad_ollama_file" >&2
    exit 1
fi
while IFS= read -r -d '' link; do
    resolved="$(readlink -f -- "$link" || true)"
    if [[ "$resolved" != "$ollama_stage/"* ]]; then
        printf 'Ollama staging symlink escapes %s: %s -> %s\n' "$ollama_stage" "$link" "$resolved" >&2
        exit 1
    fi
done < <(find "$ollama_stage" -type l -print0)
chown -hR root:root "$ollama_stage"
chmod -R a+rX,a-w "$ollama_stage"
rm -rf -- "$ollama_dir/bin" "$ollama_dir/lib"
mv -T -- "$ollama_stage/bin" "$ollama_dir/bin"
mv -T -- "$ollama_stage/lib" "$ollama_dir/lib"
rm -rf -- "$ollama_dl" "$ollama_stage"
trap - EXIT
fi

# Fetch fresh registry manifests and verify every staged blob, using the
# optional cache only on the owner-confirmed installer path.
if [[ -L "$ollama_state" ]]; then
    printf 'Refusing symlink at %s.\n' "$ollama_state" >&2
    exit 1
fi
install -d -o ollama -g ollama -m 0700 "$ollama_state"
for tuning_src in "$repo/deploy/ollama-models.sh" "$repo/deploy/app-tune"; do
    if [[ ! -f "$tuning_src" || -L "$tuning_src" ]]; then
        printf 'Expected a regular file at %s.\n' "$tuning_src" >&2
        exit 1
    fi
done
source "$repo/deploy/ollama-models.sh"
ollama_stage_models install "$ollama_state" "$ollama_registry_url" "$ollama_models_src" \
    gemma4:26b qwen3:8b nomic-embed-text:latest ${bench_model:+"$bench_model"}

# Disable dev's user-level Ollama service if reachable; otherwise print the command.
dev_uid="$(id -u dev 2>/dev/null || true)"
if [[ -n "$dev_uid" && -S "/run/user/$dev_uid/bus" ]]; then
    if ! runuser -u dev -- env XDG_RUNTIME_DIR="/run/user/$dev_uid" \
        DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$dev_uid/bus" \
        systemctl --user disable --now ollama.service 2>/dev/null; then
        printf 'Run as dev to disable the user Ollama unit:\n  systemctl --user disable --now ollama.service\n'
    fi
else
    printf 'Run as dev to disable the user Ollama unit:\n  systemctl --user disable --now ollama.service\n'
fi

if "$install_bridge"; then
    ensure_system_user protonbridge /nonexistent "$nologin"
    if [[ -L "$bridge_state" ]]; then
        printf 'Refusing symlink at %s.\n' "$bridge_state" >&2
        exit 1
    fi
    install -d -o protonbridge -g protonbridge -m 0700 "$bridge_state"
    apt-get update
    apt-get install -y pass gnupg debsig-verify
    bridge_dl="$(mktemp -d)"
    trap 'rm -rf -- "$bridge_dl"' EXIT
    printf 'Downloading Proton Mail Bridge...\n'
    curl --proto '=https' -fL --progress-bar -o "$bridge_dl/protonmail-bridge_amd64.deb" "$bridge_deb_url"
    curl --proto '=https' -fLsS -o "$bridge_dl/bridge_pubkey.gpg" "$bridge_key_url"
    curl --proto '=https' -fLsS -o "$bridge_dl/bridge.pol" "$bridge_pol_url"
    if ! gpg --show-keys --with-colons "$bridge_dl/bridge_pubkey.gpg" | grep -q "$bridge_key_id"; then
        printf 'Proton Bridge signing key %s did not match expected key ID.\n' "$bridge_key_id" >&2
        exit 1
    fi
    if [[ -n "${PROTON_BRIDGE_SHA256:-}" ]]; then
        printf '%s  %s\n' "$PROTON_BRIDGE_SHA256" "$bridge_dl/protonmail-bridge_amd64.deb" | sha256sum -c -
    fi
    gpg --dearmor --output "$bridge_dl/debsig.gpg" "$bridge_dl/bridge_pubkey.gpg"
    install -d -o root -g root -m 0755 "/usr/share/debsig/keyrings/$bridge_key_id" \
        "/etc/debsig/policies/$bridge_key_id"
    install -o root -g root -m 0644 "$bridge_dl/debsig.gpg" "/usr/share/debsig/keyrings/$bridge_key_id/debsig.gpg"
    install -o root -g root -m 0644 "$bridge_dl/bridge.pol" "/etc/debsig/policies/$bridge_key_id/bridge.pol"
    debsig-verify "$bridge_dl/protonmail-bridge_amd64.deb"
    printf 'Proton Bridge .deb sha256: %s\n' "$(sha256sum "$bridge_dl/protonmail-bridge_amd64.deb" | awk '{print $1}')"
    apt-get install -y "$bridge_dl/protonmail-bridge_amd64.deb"
    rm -rf -- "$bridge_dl"
    trap - EXIT

    # Initialize passwordless GPG key and pass store for protonbridge.
    runuser -u protonbridge -- env HOME="$bridge_state" GNUPGHOME="$bridge_state/.gnupg" \
        PASSWORD_STORE_DIR="$bridge_state/.password-store" bash -c '
        set -euo pipefail
        mkdir -p "$GNUPGHOME"
        chmod 0700 "$GNUPGHOME"
        if ! gpg --list-secret-keys --with-colons | grep -q "^sec:"; then
            gpg --batch --passphrase "" --quick-generate-key "Proton Bridge <protonbridge@localhost>" default default never
        fi
        fpr=$(gpg --list-secret-keys --with-colons | awk -F: "/^fpr:/ {print \$10; exit}")
        if [[ ! -f "$PASSWORD_STORE_DIR/.gpg-id" ]]; then
            pass init "$fpr"
        fi
    '
fi

if "$install_signal"; then
    ensure_system_user signal /var/lib/signal "$nologin"
    if [[ -L "$signal_state" ]]; then
        printf 'Refusing symlink at %s.\n' "$signal_state" >&2
        exit 1
    fi
    install -d -o signal -g signal -m 0700 "$signal_state"
    apt-get update
    apt-get install -y default-jre-headless
    signal_dl="$(mktemp -d)"
    signal_stage="$(mktemp -d)"
    trap 'rm -rf -- "$signal_dl" "$signal_stage"' EXIT
    printf 'Downloading signal-cli %s...\n' "$signal_cli_version"
    curl --proto '=https' -fL --progress-bar -o "$signal_dl/signal-cli.tar.gz" "$signal_cli_url"
    printf '%s  %s\n' "$signal_cli_sha256" "$signal_dl/signal-cli.tar.gz" | sha256sum -c -
    tar -xzf "$signal_dl/signal-cli.tar.gz" -C "$signal_stage"
    extracted="$signal_stage/signal-cli-${signal_cli_version}"
    if [[ ! -x "$extracted/bin/signal-cli" ]]; then
        printf 'Unexpected signal-cli archive layout; expected %s/bin/signal-cli.\n' "$extracted" >&2
        exit 1
    fi
    chown -hR root:root "$extracted"
    chmod -R a+rX,a-w "$extracted"
    rm -rf -- "/opt/signal-cli-${signal_cli_version}"
    mv -T -- "$extracted" "/opt/signal-cli-${signal_cli_version}"
    ln -sfnT -- "signal-cli-${signal_cli_version}" /opt/signal-cli
    ln -sfnT -- /opt/signal-cli/bin/signal-cli /usr/local/bin/signal-cli
    rm -rf -- "$signal_dl" "$signal_stage"
    trap - EXIT
    # Non-secret env for the daemon unit: the bot's own registered number.
    signal_env="$config_dir/signal.env"
    if [[ -L "$signal_env" || ( -e "$signal_env" && ! -f "$signal_env" ) ]]; then
        printf 'Expected a regular file at %s.\n' "$signal_env" >&2
        exit 1
    fi
    if [[ ! -e "$signal_env" ]]; then
        printf '%s\n' '# The signal-cli daemon serves this account (the bot'"'"'s own registered number,' \
            "# the same +number as SIGNAL_ACCOUNT in $APP.env). Register it with" \
            '# deploy/signal-setup.sh, then: sudo systemctl start signal.service' \
            'SIGNAL_ACCOUNT=' > "$signal_env"
    fi
    chown root:root "$signal_env"
    chmod 0644 "$signal_env"
fi

# The notes vault: $APP reads and writes it; with --syncthing, ACLs share it with syncthing.
# No other user, including dev, can open it.
if [[ -L "$vault" || ( -e "$vault" && ! -d "$vault" ) ]]; then
    printf 'Refusing symlink or non-directory at %s.\n' "$vault" >&2
    exit 1
fi
install -d -o "$APP" -g "$APP" -m 0770 "$vault"
if "$install_syncthing"; then
    apt-get update
    apt-get install -y syncthing acl
    install -d -o syncthing -g syncthing -m 0700 /var/lib/syncthing
    # Existing and future notes stay readable and writable by both services, whoever created them.
    setfacl -R -P -m "u:$APP:rwX,u:syncthing:rwX,o::-" "$vault"
    find "$vault" -type d -exec setfacl -m "d:u:$APP:rwx,d:u:syncthing:rwx,d:g::-,d:o::-" {} +
    # Ubuntu's per-user syncthing@ units are not used; only the sandboxed system unit runs.
    systemctl disable --now 'syncthing@syncthing.service' 2>/dev/null || true
fi

if [[ ! -d "$repo/hausvogt" || -L "$repo/hausvogt" ]]; then
    printf 'Missing package directory %s/hausvogt.\n' "$repo" >&2
    exit 1
fi
release="$(mktemp -d "$app_dir/release.XXXXXXXX")"
trap 'rm -rf -- "$release"' EXIT
install -m 0644 "$repo/pyproject.toml" "$repo/uv.lock" "$release/"
cp -RP -- "$repo/hausvogt" "$release/"
staged_special_file="$(find "$release" ! -type d ! -type f -print -quit)"
if [[ -n "$staged_special_file" ]]; then
    printf 'Build staging must contain only regular files and directories. Found %s.\n' "$staged_special_file" >&2
    exit 1
fi
(
    cd -- "$release"
    env -i PATH="$PATH" "$uv" --no-config --no-cache sync --project "$release" \
        --locked --no-dev --no-editable --python /usr/bin/python3 --no-python-downloads
)
rm -rf -- "$release/hausvogt"
install -m 0644 "$repo/deploy/egress-proxy.py" "$repo/deploy/model-gateway.py" "$release/"
# Debug access runs a root-owned copy of its script; keep that copy current while it is on.
if [[ -f "/usr/local/sbin/$APP-debug" ]]; then
    install -o root -g root -m 0755 "$repo/deploy/debug-access.sh" "/usr/local/sbin/$APP-debug"
fi
chown -hR root:root "$release"
chmod -R a+rX,a-w "$release"
# Publish at a stable path without moving the venv and invalidating its shebangs.
ln -sfnT -- "${release##*/}" "$app_dir/.current.new"
mv -Tf -- "$app_dir/.current.new" "$app_dir/current"
printf '%s\n' "$current_commit" > "$installed_file.new"
chown root:root "$installed_file.new"
chmod 0644 "$installed_file.new"
mv -Tf -- "$installed_file.new" "$installed_file"
trap - EXIT

render_template "$repo/deploy/app.service" "/etc/systemd/system/$APP.service" 0644
render_template "$repo/deploy/app-nft.service" "/etc/systemd/system/$APP-nft.service" 0644
render_template "$repo/deploy/app-image.service" "/etc/systemd/system/$APP-image.service" 0644
for unit in egress-proxy ollama model-gateway; do
    render_template "$repo/deploy/$unit.service" "/etc/systemd/system/$unit.service" 0644
done
for unit in egress-proxy egress-proxy-workspace; do
    render_template "$repo/deploy/$unit.socket" "/etc/systemd/system/$unit.socket" 0644
done
# Once Bridge is installed, every install keeps its unit current (limits included), as for Signal below.
if "$install_bridge" || [[ -f /etc/systemd/system/protonbridge.service ]]; then
    render_template "$repo/deploy/protonbridge.service" /etc/systemd/system/protonbridge.service 0644
fi
# Once Signal is installed, every install keeps its unit current without downloading signal-cli again.
signal_unit_present=false
[[ -f /etc/systemd/system/signal.service ]] && signal_unit_present=true
if "$install_signal" || "$signal_unit_present"; then
    render_template "$repo/deploy/signal.service" /etc/systemd/system/signal.service 0644
fi
if "$install_syncthing"; then
    render_template "$repo/deploy/syncthing.service" /etc/systemd/system/syncthing.service 0644
fi
if "$workspace_enabled"; then
    render_template "$repo/deploy/app-workspace.socket" "/etc/systemd/system/$APP-workspace.socket" 0644
    render_template "$repo/deploy/app-workspace.service" "/etc/systemd/system/$APP-workspace.service" 0644
    install -d -o root -g root -m 0755 "/etc/systemd/system/$APP.service.d"
    render_template "$repo/deploy/app.service.d/workspace.conf" "/etc/systemd/system/$APP.service.d/workspace.conf" 0644
fi
# --bench-model explicitly selects the owner's gateway model and RAM cap.
# Plain installs remove the benchmark settings while retaining the tune drop-ins.
gateway_dropin=/etc/systemd/system/model-gateway.service.d
ollama_dropin=/etc/systemd/system/ollama.service.d
if [[ -n "$bench_model" ]]; then
    install -d -o root -g root -m 0755 "$gateway_dropin" "$ollama_dropin"
    printf '[Service]\nEnvironment=GATEWAY_MODELS=gemma4:26b,%s\n' "$bench_model" > "$gateway_dropin/models.conf"
    printf '[Service]\nMemoryHigh=24G\nMemoryMax=25G\n' > "$ollama_dropin/bench-memory.conf"
    chmod 0644 "$gateway_dropin/models.conf" "$ollama_dropin/bench-memory.conf"
    if [[ -e "$gateway_dropin/tune.conf" || -L "$gateway_dropin/tune.conf" ]]; then
        printf 'Replacing the tuned gateway settings with --bench-model settings.\n'
        rm -f -- "$gateway_dropin/tune.conf"
    fi
else
    rm -f -- "$gateway_dropin/models.conf" "$ollama_dropin/bench-memory.conf"
fi
systemctl daemon-reload
systemctl reset-failed "$APP-nft.service" ollama.service egress-proxy.service "$APP.service" protonbridge.service signal.service syncthing.service 2>/dev/null || true
systemctl enable "$APP-nft.service" ollama.service egress-proxy.service "$APP.service"
systemctl reload-or-restart "$APP-nft.service"
# Upgrading from a service that bound the port itself requires releasing it first.
if ! systemctl is-active --quiet egress-proxy.socket; then
    systemctl stop egress-proxy.service
fi
systemctl enable --now egress-proxy.socket
if [[ "$(ollama_fingerprint)" != "$ollama_before" ]]; then
    systemctl try-restart ollama.service
else
    printf 'Ollama unchanged; leaving it running.\n'
fi
systemctl try-restart egress-proxy.service "$APP.service"
if "$install_workspace"; then
    systemctl enable --now "$APP-workspace.socket"
fi
if "$workspace_enabled"; then
    systemctl try-restart "$APP-workspace.service"
fi
if "$install_bridge"; then
    systemctl enable protonbridge.service
    systemctl try-restart protonbridge.service || true
fi
if "$install_signal"; then
    systemctl enable signal.service
fi
if "$install_signal" || "$signal_unit_present"; then
    systemctl try-restart signal.service || true
fi
if "$start_model_gateway"; then
    systemctl restart model-gateway.service
    gateway_runtime=$(systemctl show model-gateway.service --property=RuntimeMaxUSec --value)
    printf 'Model gateway on 127.0.0.1:11435 for %s (chat only). Stop early: sudo systemctl stop model-gateway\n' \
        "$gateway_runtime"
fi
if "$install_syncthing"; then
    systemctl enable syncthing.service
    systemctl restart syncthing.service || true
fi
# Publish only owner-reviewed code under trusted, root-owned directories.
for dir in /usr/local/sbin /usr/local/lib "/usr/local/lib/$APP"; do
    if [[ ! -e "$dir" && ! -L "$dir" ]]; then
        install -d -o root -g root -m 0755 -- "$dir"
    fi
    if ! [[ -d "$dir" ]] || ! root_owned_path "$dir"; then
        printf 'Unsafe tuning helper directory: %s\n' "$dir" >&2
        exit 1
    fi
done
install_tuning_file() (
    local mode="$1" src="$2" dst="$3" tmp
    tmp=$(mktemp "${dst%/*}/.${APP}-tune.XXXXXXXX")
    trap 'rm -f -- "$tmp"' EXIT
    install -T -o root -g root -m "$mode" -- "$src" "$tmp"
    mv -Tf -- "$tmp" "$dst"
)
install_tuning_file 0644 "$repo/deploy/ollama-models.sh" "/usr/local/lib/$APP/ollama-models.sh"
render_template "$repo/deploy/app-tune" "/usr/local/sbin/$APP-tune" 0755
render_template "$repo/deploy/app-image" "/usr/local/sbin/$APP-image" 0755
if [[ "$dev_tuning" == enable ]]; then
    if ! (root_owned_path /etc && root_owned_path /etc/sudoers.d && [[ -d /etc/sudoers.d ]]); then
        printf 'Unsafe sudoers directory.\n' >&2
        exit 1
    fi
    (
        sudoers_tmp=$(mktemp "/etc/sudoers.d/.${APP}-tune.XXXXXXXX")
        trap 'rm -f -- "$sudoers_tmp"' EXIT
        {
            printf '%s\n' "dev ALL=(root) NOPASSWD: /usr/local/sbin/$APP-tune"
        } > "$sudoers_tmp"
        chown root:root -- "$sudoers_tmp"
        chmod 0440 -- "$sudoers_tmp"
        visudo -cf "$sudoers_tmp"
        mv -Tf -- "$sudoers_tmp" "$tuning_sudoers"
    )
fi

find "$app_dir" -mindepth 1 -maxdepth 1 -type d -name 'release.????????' \
    ! -samefile "$release" -exec rm -rf -- {} +

# The firewall only lets the ollama user answer connections on 11434. Check through it, as $APP.
if systemctl is-active --quiet ollama.service; then
    ollama_reachable=false
    for _ in {1..30}; do
        if runuser -u "$APP" -- curl -fsS -m 5 -o /dev/null http://127.0.0.1:11434/api/version; then
            ollama_reachable=true
            break
        fi
        sleep 2
    done
    if "$ollama_reachable"; then
        printf 'Checked: Hausvogt can reach Ollama through the firewall.\n'
    else
        printf '\nWARNING: Hausvogt cannot reach Ollama on 127.0.0.1:11434. The bot will not answer.\n' >&2
        printf 'Send this message to the coding agent.\n' >&2
    fi
fi

printf '\nEdit %s with sudoedit and configure local Ollama and Proton Bridge.\n' "$config_file"
printf '%s\n' "Start: sudo systemctl start ollama.service $APP.service" \
    "Logs:  sudo journalctl --namespace=$APP -f" \
    'See docs/SECURITY.md for Proton Bridge CLI login and deployment checks.'
if "$install_bridge"; then
    cat <<EOF
One-time Proton Bridge login (run as root):
  sudo -u protonbridge env HOME=$bridge_state GNUPGHOME=$bridge_state/.gnupg PASSWORD_STORE_DIR=$bridge_state/.password-store XDG_CONFIG_HOME=$bridge_state/.config XDG_DATA_HOME=$bridge_state/.local/share XDG_CACHE_HOME=$bridge_state/.cache /usr/bin/protonmail-bridge --cli
Then type: login -> info -> exit, and run: sudo systemctl start protonbridge.service
EOF
fi
if "$install_signal"; then
    cat <<EOF
One-time Signal registration (run as root, needs the bot's spare number and a captcha):
  sudo bash $repo/deploy/signal-setup.sh
Set SIGNAL_ACCOUNT in $config_file and $config_dir/signal.env to that +number, and set
SIGNAL_OWNER to your personal Signal number. Then: sudo systemctl start signal.service $APP.service
See docs/SIGNAL.md for the full flow and the registration-lock PIN.
EOF
fi
if "$install_syncthing"; then
    cat <<EOF
Pair your phone and laptop with the notes vault (run as root):
  sudo bash $repo/deploy/syncthing-setup.sh
See docs/NOTES.md for the Obsidian side.
EOF
fi
if "$install_driver"; then
    printf 'Reboot before using Ollama with the newly installed NVIDIA driver.\n'
fi
