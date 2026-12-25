# Hausvogt deployment security

Installs made before the project was renamed from Sidekick keep their old system names: the installer detects `/etc/sidekick/sidekick.env` and uses `sidekick` wherever this guide says `hausvogt` (service user, units, paths, journal namespace and tuning helper).

## Install and operate

Run from the root of a trusted checkout on Ubuntu with systemd, cgroup eBPF
firewall support, `nftables`, and a root-owned `uv` executable at
`/usr/local/bin/uv`. The executable and its parent directories must be free of
symlinks and group/world write access. The optional driver install requires
configured APT sources that still provide the package.

Open a root login shell with `sudo -i` and create a private download directory.
Set `uv_version` to the release tag you selected and `uv_target` to the archive
target for the host. The example uses 64-bit x86 Ubuntu.
[Official uv releases and checksums](https://github.com/astral-sh/uv/releases)

```sh
(
    set -eu
    umask 077
    uv_dir=$(mktemp -d)
    trap 'rm -rf -- "$uv_dir"' EXIT
    cd "$uv_dir"
    uv_version=0.13.13
    uv_target=x86_64-unknown-linux-gnu
    uv_archive="uv-$uv_target.tar.gz"
    uv_url="https://releases.astral.sh/github/uv/releases/download/$uv_version/$uv_archive"
    curl --proto '=https' -fLsS -O "$uv_url" -O "$uv_url.sha256"
    sha256sum -c "$uv_archive.sha256"
    tar -xzf "$uv_archive"
    install -o root -g root -m 0755 -T "uv-$uv_target/uv" /usr/local/bin/uv
)
```

Exit the root shell and run the installer from the trusted checkout. The
installer prints the current git commit and any commits since the last installed
commit recorded in `/opt/hausvogt/INSTALLED`, and requires typing `yes` (unless
`--yes` is passed) so the owner can review any changes before installing as root.

```sh
sudo ./deploy/install.sh
```

Optional flags:

- `--driver`: install `nvidia-driver-580` (reboot afterwards).
- `--bridge`: download Proton Mail Bridge's `.deb`, verify its cryptographic
  signature with `debsig-verify` (key `E2C75D68E6234B07`, plus optional
  `PROTON_BRIDGE_SHA256`), install it, create system user `protonbridge` with
  `/var/lib/protonbridge` (`0700`), initialize a passwordless GPG key and `pass`
  store for `protonbridge`, and enable `protonbridge.service`.
- `--lockdown-dev`: (requires `sudo`, asks for `yes` unless `--yes` is passed)
  re-enable Docker's apt source for Ubuntu 26.04 (`resolute`, falling back to
  `plucky` with a warning if unpublished), install `uidmap`, load an AppArmor
  profile for `/usr/bin/rootlesskit`, remove `dev` from `docker` and `adm`,
  configure rootless Docker for `dev`, and print Kurtosis/session notes.
- `--dev-tuning` grants `dev` passwordless access to the model tuning helper.
- `--no-dev-tuning` revokes that access. Plain installs preserve the sudo rule.
- `--yes`: skip the interactive `yes` confirmation prompt.

### Optional model tuning for dev

After the owner runs `sudo ./deploy/install.sh --dev-tuning` from a reviewed
checkout, `dev` can run `sudo /usr/local/sbin/hausvogt-tune` with:

- `status` to see Ollama tuning, gateway status, local model sizes, and free disk.
- `ollama-env KEY=VALUE ...` to replace the allowlisted Ollama performance
  settings and restart Ollama. Use `ollama-env --reset` to restore the installed
  defaults. The installed memory cap still applies.
- `pull NAME:TAG` and `remove NAME:TAG` to manage Ollama library models. Pulls
  verify registry digests, cap the download at 30 GiB, and require a 20 GiB
  disk reserve. Removal protects both bundled models and the configured model.
- `gateway HOURS [NAME:TAG ...]` to enable the chat-only gateway for 1–24 hours
  with `gemma4:26b` and any listed local models. An owner install with
  `--bench-model` replaces the tuned gateway settings.

The helper logs its arguments as `hausvogt-tune` and runs the installed,
root-owned code with a clean environment. Its access covers model tuning only.
Mail, secrets, service logs, network policy, and the other units stay private.
The installed firewall checks the Ollama listener's user during connection
setup to protect prompts while Ollama restarts.
Run `sudo ./deploy/install.sh --no-dev-tuning` to revoke the sudo rule. Existing
tuning and a running gateway remain in effect until reset, stopped, or expired.

### Optional image mode

The root-only `hausvogt-image` switch unloads Gemma and stops Ollama before
starting FLUX. The two systemd units conflict so an Ollama start also stops
FLUX. The FLUX unit runs as `flux` with read-only model files, restricted CUDA
device access, and the same private IPC and filesystem protections as Ollama.
The server binds to `127.0.0.1:12345`. The firewall checks the listener UID
during the TCP handshake, allows only Hausvogt and root to connect, and drops
network traffic from `flux` except replies on that listener.

Only the owner’s direct Signal message text is sent as the prompt. The image
request bypasses the chat agent, quoted messages, email, and calendar.
PNG attachments use inline Signal JSON-RPC data. Installation is opt-in and
verifies the model downloads against pinned SHA-256 hashes. See
[Image mode](IMAGE.md) for setup and switching commands.

### Ollama and Proton Mail Bridge setup

`install.sh` installs Ollama system-wide into root-owned `/opt/ollama`, creates
system user `ollama`, moves only `gemma4:26b` and `qwen3:8b` into
`/var/lib/ollama/models` (`0700` owned by `ollama`), and configures
`ollama.service` on `127.0.0.1:11434` with GPU device access (`/dev/nvidia*`).
If `dev`'s user-level `ollama.service` is still active, disable it as `dev`:

```sh
systemctl --user disable --now ollama.service
```

When using Proton Mail Bridge (`sudo ./deploy/install.sh --bridge`), perform the
one-time interactive login as `protonbridge` before starting the service:

```sh
sudo -u protonbridge env \
    HOME=/var/lib/protonbridge \
    GNUPGHOME=/var/lib/protonbridge/.gnupg \
    PASSWORD_STORE_DIR=/var/lib/protonbridge/.password-store \
    XDG_CONFIG_HOME=/var/lib/protonbridge/.config \
    XDG_DATA_HOME=/var/lib/protonbridge/.local/share \
    XDG_CACHE_HOME=/var/lib/protonbridge/.cache \
    /usr/bin/protonmail-bridge --cli
```

At the `>>>` prompt, run `login` (using your Proton Mail address and Bridge
password), check `info` for the IMAP username/password on `127.0.0.1:1143`, and
run `exit`. Then configure Hausvogt and start the services:

```sh
sudoedit /etc/hausvogt/hausvogt.env
sudo systemctl start ollama.service protonbridge.service hausvogt.service
sudo systemctl status hausvogt-nft.service ollama.service protonbridge.service egress-proxy.service hausvogt.service
sudo journalctl --namespace=hausvogt -f
```

The installer enables `hausvogt-nft.service`, `ollama.service`,
`egress-proxy.service`, and `hausvogt.service` (plus `protonbridge.service` with
`--bridge`) at boot. Re-run it to deploy a new checkout. It preserves existing
configuration and state, switches to a newly built release, and restarts
already-running units.

## Isolation from `dev`

Assuming `dev` is removed from `docker` (and has no active `sudo` session):

| Capability / Asset | `dev` (untrusted user) | Notes / Owner `sudo` required |
| --- | --- | --- |
| Read `/etc/hausvogt/hausvogt.env` or `/var/lib/hausvogt` | Blocked (`0700` root / `hausvogt`) | Edit via `sudoedit` |
| Read `/var/lib/ollama` or `/var/lib/protonbridge` | Blocked (`0700` dedicated UIDs) | Manage via `sudo` |
| `ptrace` or read memory of `hausvogt`, `ollama`, `protonbridge` | Blocked (different UIDs) | Inspect via `sudo` |
| Swap `hausvogt`, `ollama`, or `protonbridge` binaries/models | Blocked (`root`-owned `/opt/*`, `/usr/bin/*`) | Update via `sudo ./deploy/install.sh` |
| Query Ollama (`11434`), Bridge IMAP (`1143`), Bridge SMTP (`1025`), or egress proxy (`18765`) | Blocked (`hausvogt-nft.conf` `skuid` filter) | Only `hausvogt`, `root` (and `ollama` for `11434`) allowed |
| Read Hausvogt/Ollama/Bridge logs via `adm` group | Blocked (`LogNamespace=hausvogt`, `LogLevelMax=info`) | Read via `sudo journalctl --namespace=hausvogt`; removing `dev` from `adm` is optional |
| Escalate via `docker` group or cached `sudo` | **Allowed until removed** | Run `sudo ./deploy/install.sh --lockdown-dev`; close open `sudo` sessions |

**Warning:** As long as `dev` is a member of the `docker` group or has an open
`sudo` session (or cached `sudo` credentials), isolation from `dev` is **not
real** — `docker` grants root-equivalent access to the host filesystem and
running processes. Run `sudo ./deploy/install.sh --lockdown-dev` to remove `dev`
from `docker` and `adm` and migrate `dev` to rootless Docker.

### Rootless Docker for dev

`sudo ./deploy/install.sh --lockdown-dev` is idempotent (prompts for `yes` unless
`--yes` is passed) and performs these steps on Ubuntu 26.04 (`resolute`):

1. **Re-enable Docker's apt source and upgrade Docker:** re-enables
   `/etc/apt/sources.list.d/docker.list` (renaming `docker.list.disabled` if
   present), switches `plucky` to `resolute` while keeping the existing
   `signed-by` keyring (falling back to `plucky` with a warning if `resolute`
   is not yet published by Docker), runs `apt-get update`, and upgrades
   `docker-ce`, `docker-ce-cli`, `containerd.io`, `docker-ce-rootless-extras`,
   `docker-buildx-plugin`, and `docker-compose-plugin`.
2. **Install `uidmap`:** runs `apt-get install -y uidmap` for `newuidmap` and
   `newgidmap` (`/etc/subuid` and `/etc/subgid` already allocate `dev:100000:65536`,
   and `slirp4netns` is installed).
3. **AppArmor profile for `rootlesskit`:** installs
   `/etc/apparmor.d/usr.bin.rootlesskit` granting `userns,` for
   `/usr/bin/rootlesskit` and reloads it with `apparmor_parser -r`, leaving
   `kernel.apparmor_restrict_unprivileged_userns=1` enabled globally.
4. **Remove `dev` from privileged groups:** runs `gpasswd -d dev docker` and
   `gpasswd -d dev adm` (skipping any group `dev` is already removed from).
5. **Configure rootless Docker for `dev`:** writes
   `DOCKER_HOST=unix:///run/user/1000/docker.sock` to
   `~dev/.config/environment.d/docker.conf`, and via `runuser -l dev` (with
   `XDG_RUNTIME_DIR` and `DBUS_SESSION_BUS_ADDRESS`) runs
   `dockerd-rootless-setuptool.sh install` and `systemctl --user enable --now docker`
   (or prints those commands if the user D-Bus session is unreachable).
6. **Kurtosis migration:** lists any existing rootful `kurtosis-*` containers
   and volumes without deleting them. After lockdown, run
   `kurtosis engine restart` as `dev` against rootless Docker and recreate
   enclaves; remove old rootful containers/volumes with `sudo docker ...`.
7. **Session refresh:** `dev` must log out and back in (or reboot) for group
   removal to apply, and any open `sudo` session for `dev` still bypasses
   isolation.

**Rollback** (if rootless Docker must be reverted):

```sh
sudo gpasswd -a dev docker
# As dev:
systemctl --user disable --now docker
rm -f ~/.config/environment.d/docker.conf
```

### Agent cannot reach `dev`

Even if `hausvogt`, `ollama`, or `protonbridge` is fully compromised, systemd sandboxing (`ProtectHome=yes`, `ProtectSystem=strict`, `PrivateTmp=yes`, `PrivateIPC=yes`, `TemporaryFileSystem=/dev/shm`, `ProtectProc=invisible`, `InaccessiblePaths`, `RestrictNamespaces=yes`) and `deploy/hausvogt-nft.conf` prevent the service users from reaching `dev`'s files, IPC, processes, or local services:

| Service user | Loopback & host-local (`fib daddr type local`) reachability | External network | `AF_UNIX` & IPC | Writable paths |
| --- | --- | --- | --- | --- |
| `hausvogt` | TCP to `11434` (Ollama), `12345` (FLUX), `1143` (Bridge IMAP), `18765` (egress proxy), `19500` (signal-cli) only; all other loopback (`127.0.0.0/8`, `::1`, `::ffff:127.0.0.0/104`) and host-local IPs blocked | None (`IPAddressDeny=any`, `IPAddressAllow=localhost`; proxy-only) | `AF_INET`/`AF_INET6` only (`AF_UNIX` disabled); `PrivateIPC=yes`, private `/dev/shm` | `/var/lib/hausvogt` (`0700`) |
| `ollama` | Replies on `11434`; new outbound TCP to `127.0.0.1` high ports `32768-65535` for its own runner processes; all other loopback & host-local IPs blocked | None (`IPAddressDeny=any`, `IPAddressAllow=localhost`) | `AF_UNIX` kept for CUDA (`@cuda-uvmfd-*`); `PrivateIPC=yes`, private `/dev/shm` | `/var/lib/ollama` (`0700`) |
| `flux` | Replies on `127.0.0.1:12345` only | None | `AF_UNIX` kept for CUDA, private IPC and `/dev/shm` | `/run/hausvogt-image` (runtime marker) |
| `protonbridge` | Replies on `1143`/`1025`; DNS (`53` UDP/TCP) to `127.0.0.53` only; all other loopback & host-local IPs blocked | TCP `443` only. Private, link-local, CGNAT, and `0.0.0.0/8` destinations are blocked. | `AF_UNIX` for local Bridge/pass IPC (`InaccessiblePaths` blocks `/run/user`, `/run/dbus`); `PrivateIPC=yes`, private `/dev/shm` | `/var/lib/protonbridge` (`0700`) |
| `signal` | Replies on `19500` (JSON-RPC daemon); DNS (`53` UDP/TCP) to `127.0.0.53` only; all other loopback & host-local IPs blocked | TCP `443` only. Private, link-local, CGNAT, and `0.0.0.0/8` destinations are blocked. | `AF_UNIX`, `AF_INET`/`AF_INET6`; `PrivateIPC=yes`, private `/dev/shm` | `/var/lib/signal` (`0700`) |

**Residual risks:**
- **Kernel and GPU driver exploits.** The services share the host Linux kernel. `ollama` and `flux` have `DevicePolicy=closed` access to `/dev/nvidia*` (`PrivateDevices=no`), so a kernel or NVIDIA driver vulnerability could bypass user-space and nftables isolation.
- **Ollama ephemeral runner ports.** `hausvogt-nft.service` loads `deploy/hausvogt-nft.conf` `Before=ollama.service`, when `/sys/fs/cgroup/system.slice/ollama.service` does not yet exist (and `nft` resolves `socket cgroupv2` paths at load time), so `ollama` outbound loopback TCP is restricted to high ports `32768-65535`, because Ollama picks llama-server ports itself, above the kernel's ephemeral range. Any unauthenticated `dev` service or rootless-docker published port listening on `127.0.0.1:32768-65535` would be reachable from a compromised `ollama` process (ports `< 32768` are blocked).
- **Proton Bridge DNS tunneling.** `protonbridge` can send DNS queries (`53` UDP/TCP) via `127.0.0.53`, which could theoretically be used for DNS tunneling. It can also send HTTPS (`tcp/443`) to destinations outside the blocked ranges.
- **Abstract Unix sockets.** `ollama.service` and `hausvogt-image.service` (for CUDA `@cuda-uvmfd-*`) and `protonbridge.service` (for `gpg-agent`/`pass` IPC) retain `AF_UNIX`. Abstract Unix sockets live in the host network namespace and bypass filesystem sandboxing, so any unauthenticated abstract socket listener owned by `dev` could be reached from `ollama` or `protonbridge`. Check for `dev`-owned abstract sockets with `ss -xlp | grep @`.
- **GPU memory side channels.** `dev` can still use the GPU (`/dev/nvidia*`), so GPU memory side channels against Ollama are a residual risk; mitigation would be removing `dev`'s GPU access.
- **Agent tool surface.** Auditing `hausvogt/` confirms no `subprocess`, `os.system`, `exec`, `eval`, or arbitrary-path `open` is exposed to or reachable from agent tools.

## Threat model and limits

- **Prompt injection through mail or calendar events.** Hausvogt treats those
  inputs as untrusted. Moving or marking mail and changing facts, reminders, or
  sender rules after reading them need an Approve tap. Todo changes run without
  approval, so an injected email can add, change, or remove todos. Drafts save without
  approval because they never leave the owner's mailbox. A malicious item can
  still shape a summary, elicit sensitive information in a reply, or induce the
  owner to approve a harmful action. Review action previews.
- **Hidden text in HTML mail.** Stripping uses a best-effort denylist. The
  extracted text remains untrusted.
- **Malformed or oversized mail.** Hausvogt bounds MIME parsing and shows an
  untrusted notice with available headers when it cannot safely read a body.
- **Malformed or oversized calendar recurrences.** Hausvogt skips malformed events and limits recurrence expansion per feed.
- **Public export.** The publish script checks file contents, relative paths, and symlink targets for private terms.
- **Forged owner address.** With `IGNORE_OWN_EMAIL` enabled, a sender who forges
  one of the owner's addresses can hide their own message from Hausvogt. The
  message stays unread in the mailbox and gains no trust.
- **Actions taken without a tap.** Hausvogt files mail into `Folders/Hausvogt Low`
  on its own when triage scores it low and it carries a `List-Unsubscribe`
  header, or when the owner set or taught a `low` rule for its sender. It only
  moves mail; nothing is deleted, and urgent mail and `keep` senders are never
  filed. An attacker can at most get their own email filed. Hausvogt also marks
  inbox mail read once it has shown it to the owner (a push, a brief, or
  `/inbox`), and marks low-priority mail read when it triages it. Code picks
  those messages, never the model, and it checks UIDVALIDITY first so a
  renumbered mailbox can't redirect the flag. An attacker can at most get their
  own email marked read. The owner's own Signal commands (`archive`, `reply`,
  `ignore`, `/unsubscribe draft`, `approve N`) run directly, because Hausvogt
  answers only Signal messages from `SIGNAL_OWNER`, and Signal authenticates the
  sender cryptographically.
  Unsubscribe links come from the emails and are shown, never opened.
- **Malicious or synced notes.** The Obsidian vault at `/var/lib/hausvogt-vault`
  syncs from the owner's devices, so its text is untrusted like email: reading a
  note taints the turn, and `save_note` and `add_to_daily_note` then need an
  Approve tap. The `/note` command and the top 3 and check-in logging write the
  owner's own words directly. Hausvogt writes only `Hausvogt/` and `Daily/`,
  never follows symlinks (each path component is opened with `O_NOFOLLOW`), and
  replaces files by rename. ACLs limit the vault to the `hausvogt` and
  `syncthing` users. Syncthing runs as its own sandboxed user; its API on
  loopback port 8384 is firewalled to `syncthing` and root, and its keys in
  `/var/lib/syncthing` are inaccessible to every other service. A device that
  pairs with the vault can read all notes, so pair only your own devices.
- **Lost bot number.** The bot's Signal account has a registration-lock PIN,
  so whoever later gets its phone number cannot re-register it without the PIN.
  The signal-cli keys live in `/var/lib/signal`, readable only by the `signal`
  user; the daemon listens on loopback port 19500, firewalled to `hausvogt` and
  root.
- **Compromised dependency.** The uv-built venv and application are root-owned
  under `/opt/hausvogt`. The installer copies the project into a private,
  root-owned staging directory, rejects symlinks in the staged tree, and runs
  uv from there with `--no-config --no-cache`. Ollama is similarly staged into
  root-owned `/opt/ollama`. Runtime uses the installed console entry point
  directly.
- **Outlook MSAL token cache.** When `OUTLOOK_CLIENT_ID` is configured,
  `hausvogt outlook-login` stores the MSAL token cache (including the OAuth
  refresh token) in `DATA_DIR/outlook_token.json` with mode `0600` inside
  `/var/lib/hausvogt` (mode `0700`), readable only by the `hausvogt` user.
  Revoke the session or app consent in Microsoft Entra / account security
  settings if exposed.
- **Network egress and loopback firewall.** Systemd blocks direct non-loopback
  IP traffic from `hausvogt.service` and `ollama.service`. The separate
  dynamic-UID proxy serves `127.0.0.1:18765` from a root-owned systemd socket
  (so no local user can take the port while the proxy restarts) and accepts CONNECT only to
  `calendar.proton.me:443`, `login.microsoftonline.com:443`,
  `graph.microsoft.com:443`, and `smtp.gmail.com:465` (calendar invites from
  Hausvogt's own Gmail account, addressed only to `INVITE_TO`), plus any hostnames root lists in
  `EGRESS_EXTRA_HOSTS` in `/etc/hausvogt/egress.env` (port 443 only; IP literals
  and wildcards are rejected). `hausvogt-nft.service` loads
  `deploy/hausvogt-nft.conf` (`table inet hausvogt`) on the `output` hook so
  only `hausvogt` and `root` (plus `ollama` for `11434`) can connect to
  loopback ports `11434`, `12345`, `1143`, `18765`, and `19500` (the signal-cli daemon),
  blocks all local processes from Bridge SMTP (`1025`), and restricts outbound
  loopback, host-local (`fib daddr type local`), and non-HTTPS traffic from
  `hausvogt`, `ollama`, `protonbridge`, and `signal`. The `signal` and
  `protonbridge` users may reach the local DNS stub and connect on TCP `443`
  outside the blocked ranges listed in the egress table. Signal uses rotating
  CDN endpoints that cannot be host-allowlisted.
- **Optional workspace.** `hausvogt-workspace` runs as a dedicated user. It uses a
  permission-restricted Unix socket and a separate, initially disabled allowlist
  on proxy port `18766`. Workspace reads enter the same approval boundary as
  mail reads. See [Workspace files and web reading](WORKSPACE.md).
- **Logs.** `hausvogt/` does not log email subjects, bodies, or senders. All
  Hausvogt-related units use `LogLevelMax=info` and `LogNamespace=hausvogt`
  so logs are written to a dedicated journal namespace inaccessible to `adm`.

## Verification

```sh
systemd-analyze verify deploy/hausvogt.service deploy/egress-proxy.service deploy/ollama.service deploy/protonbridge.service deploy/hausvogt-nft.service
systemd-analyze security --offline=true deploy/hausvogt.service deploy/egress-proxy.service deploy/ollama.service deploy/protonbridge.service deploy/hausvogt-nft.service
bash -n deploy/install.sh
.venv/bin/python -m pytest deploy/tests -q
```

On Ubuntu with systemd 259, all unit files verified (noting that
`/opt/ollama/bin/ollama` and `/usr/bin/protonmail-bridge` only exist after
running `install.sh` as root). Offline exposure levels:
- `hausvogt.service`: **0.9** (`SAFE`)
- `egress-proxy.service`: **1.1** (`OK`)
- `ollama.service`: **1.1** (`OK`)
- `protonbridge.service`: **1.1** (`OK`)
- `hausvogt-nft.service`: **1.9** (`OK`)
