import re
import subprocess
from pathlib import Path

import pytest

DEPLOY_DIR = Path(__file__).resolve().parents[1]


def _rendered_services(render_template, app: str = "sidekick") -> dict[str, str]:
    services = {}
    for path in DEPLOY_DIR.glob("*.service"):
        name = f"{app}{path.name[3:]}" if path.name.startswith("app") and path.name[3:4] in (".", "-") else path.name
        services[name] = render_template(path.read_text(), app)
    return services


@pytest.mark.parametrize("app", ["hausvogt", "sidekick"])
def test_nft_conf_structure(app: str, render_template):
    text = render_template((DEPLOY_DIR / "app-nft.conf").read_text(), app)
    assert text.count("{") == text.count("}") and text.count("{") >= 2
    assert f"table inet {app}\ndelete table inet {app}\n" in text
    assert "type filter hook output priority filter; policy accept;" in text
    for port, user in (("11434", "ollama"), ("18765", "root"), ("18766", "root"),
                       ("{ 1143, 1025 }", "protonbridge"), ("19500", "signal")):
        handshake = f'oifname "lo" tcp sport {port} tcp flags & (syn | ack) == (syn | ack)'
        assert text.index(f'{handshake} meta skuid "{user}" accept') < text.index(f'{handshake} drop')
    for addr in ("ip daddr 127.0.0.0/8", "ip6 daddr ::1", "ip6 daddr ::ffff:127.0.0.0/104"):
        assert re.search(rf"{re.escape(addr)} tcp dport 11434 meta skuid \{{ \"{app}\", \"root\", \"ollama\", \"modelgw\" \}} accept", text)
        assert re.search(rf"{re.escape(addr)} tcp dport \{{ 1143, 18765, 19500 \}} meta skuid \{{ \"{app}\", \"root\" \}} accept", text)
        assert re.search(rf"{re.escape(addr)} tcp dport \{{ 11434, 1143, 1025, 18765, 19500 \}} reject with tcp reset", text)

    for user, chain in ((app, f"{app}_out"), ("ollama", "ollama_out"), ("protonbridge", "protonbridge_out"), ("signal", "signal_out")):
        assert f'meta skuid "{user}" jump {chain}' in text

    assert "ip daddr 127.0.0.0/8 tcp dport { 11434, 1143, 18765, 19500 } accept" in text
    # Syncthing's API can rewrite the vault, so only syncthing and root may reach it.
    for addr in ("ip daddr 127.0.0.0/8", "ip6 daddr ::1", "ip6 daddr ::ffff:127.0.0.0/104"):
        assert f'{addr} tcp dport 8384 meta skuid {{ "syncthing", "root" }} accept' in text
        assert f"{addr} tcp dport 8384 reject with tcp reset" in text
    assert 'meta skuid "syncthing" jump syncthing_out' in text
    syncthing_out = text.split("chain syncthing_out {", 1)[1].split("}\n", 1)[0]
    assert "jump reject_local" in syncthing_out and "11434" not in syncthing_out
    assert "ip daddr 127.0.0.1 tcp dport 32768-65535 accept" in text
    assert "tcp dport >= 1024" not in text
    assert "ip daddr 127.0.0.53 udp dport 53 accept" in text
    assert "ip daddr 127.0.0.53 tcp dport 53 accept" in text
    assert "tcp dport 443 accept" in text
    assert "fib daddr type local meta l4proto tcp reject with tcp reset" in text
    assert "fib daddr type local drop" in text
    assert "ip6 daddr { ::1, ::ffff:127.0.0.0/104 } meta l4proto tcp reject with tcp reset" in text


def test_install_bash_syntax_and_lockdown_dev_requires_root():
    install_sh = DEPLOY_DIR / "install.sh"
    syntax = subprocess.run(["bash", "-n", str(install_sh)], capture_output=True, text=True, check=False)
    assert syntax.returncode == 0, syntax.stderr

    res = subprocess.run([str(install_sh), "--lockdown-dev"], capture_output=True, text=True, check=False)
    assert res.returncode == 1
    assert "Run this installer with sudo" in res.stderr


@pytest.mark.parametrize("resolute_available", [True, False])
def test_lockdown_dev_offline_flow(run_lockdown_dev, resolute_available):
    original_content = (
        "# deb [arch=amd64 signed-by=/etc/apt/keyrings/docker.gpg] "
        "https://download.docker.com/linux/ubuntu plucky stable\n"
    )
    res, etc_apt, apparmor_dir, dev_home, log_file = run_lockdown_dev(
        "docker.list",
        original_content,
        resolute_available=resolute_available,
        resolute_pattern="resolute",
    )
    assert res.returncode == 0, res.stderr

    docker_list = etc_apt / "docker.list"
    docker_bak = etc_apt / "docker.list.bak"
    assert docker_list.exists()
    assert docker_bak.exists()
    assert docker_bak.read_text() == original_content
    assert not (etc_apt / "docker.list.disabled").exists()
    content = docker_list.read_text()
    assert content.startswith("deb [arch=amd64 signed-by=/etc/apt/keyrings/docker.gpg]")
    if resolute_available:
        assert "ubuntu resolute stable" in content
    else:
        assert "ubuntu plucky stable" in content
        assert "not yet published; keeping plucky" in res.stderr

    profile = apparmor_dir / "usr.bin.rootlesskit"
    assert profile.exists()
    profile_text = profile.read_text()
    assert "/usr/bin/rootlesskit flags=(unconfined)" in profile_text
    assert "userns," in profile_text

    conf = dev_home / ".config" / "environment.d" / "docker.conf"
    assert conf.read_text() == "DOCKER_HOST=unix:///run/user/1000/docker.sock\n"

    calls = log_file.read_text()
    assert "runuser -u dev -- tee" in calls
    assert "Dir::Etc::sourcelist" not in calls
    assert "apt-get install -y docker-ce docker-ce-cli containerd.io docker-ce-rootless-extras docker-buildx-plugin docker-compose-plugin" in calls
    assert "apt-get install -y uidmap" in calls
    assert f"apparmor_parser -r {profile}" in calls
    assert "gpasswd -d dev docker" in calls
    assert "gpasswd -d dev adm" in calls

    assert "kurtosis engine restart" in res.stdout
    assert "log out and back in" in res.stdout
    assert "sudo session" in res.stdout


@pytest.mark.parametrize("resolute_available", [True, False])
def test_lockdown_dev_deb822_sources(run_lockdown_dev, resolute_available):
    original_content = (
        "Types: deb\n"
        "URIs: https://download.docker.com/linux/ubuntu\n"
        "Suites: plucky\n"
        "Components: stable\n"
        "Enabled: no\n"
    )
    res, etc_apt, _apparmor_dir, _dev_home, _log_file = run_lockdown_dev(
        "docker.sources",
        original_content,
        resolute_available=resolute_available,
        resolute_pattern="Suites:.*resolute",
        groups="dev",
    )
    assert res.returncode == 0, res.stderr

    docker_sources = etc_apt / "docker.sources"
    docker_bak = etc_apt / "docker.sources.bak"
    assert docker_sources.exists()
    assert docker_bak.exists()
    assert docker_bak.read_text() == original_content
    assert not (etc_apt / "docker.sources.disabled").exists()
    content = docker_sources.read_text()
    assert "Enabled: yes\n" in content
    if resolute_available:
        assert "Suites: resolute\n" in content
    else:
        assert "Suites: plucky\n" in content
        assert "not yet published; keeping plucky" in res.stderr


def test_systemd_units_hardening(render_template):
    units = _rendered_services(render_template, "sidekick")
    for name in ("sidekick.service", "egress-proxy.service", "ollama.service", "protonbridge.service",
                 "syncthing.service", "sidekick-workspace.service"):
        content = units[name]
        assert "LogNamespace=sidekick" in content, name
        # RestrictFileSystems fails with EPERM under PrivateUsers=yes (BPF from a user namespace).
        assert "RestrictFileSystems=" not in content, name
        assert "LogLevelMax=info" in content, name
        for expected in (
            "PrivateIPC=yes",
            "TemporaryFileSystem=/dev/shm",
            "SystemCallFilter=~@privileged @resources @mount @debug @cpu-emulation @obsolete @raw-io",
            "RestrictNamespaces=yes",
            "LockPersonality=yes",
            "ProtectKernelLogs=yes",
            "ProtectClock=yes",
            "RemoveIPC=yes",
            "KeyringMode=private",
            "-/run/lock",
        ):
            assert expected in content, f"{name} missing {expected}"

    sidekick = units["sidekick.service"]
    assert "RestrictAddressFamilies=AF_INET AF_INET6\n" in sidekick
    assert "AF_UNIX" not in sidekick
    assert "MemoryDenyWriteExecute=yes" in sidekick

    ollama = units["ollama.service"]
    for expected in (
        "User=ollama",
        "PrivateDevices=no",
        "DevicePolicy=closed",
        "DeviceAllow=/dev/nvidia0 rw",
        "IPAddressDeny=any",
        "IPAddressAllow=localhost",
        "RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX",
        "MemoryHigh=24G",
        "MemoryMax=25G",
        "MemorySwapMax=0",
        "OLLAMA_HOST=127.0.0.1:11434",
        "OLLAMA_KEEP_ALIVE=-1",
        "OLLAMA_CONTEXT_LENGTH=16384",
        "OLLAMA_FLASH_ATTENTION=1",
        "OLLAMA_KV_CACHE_TYPE=q8_0",
        "OLLAMA_GPU_OVERHEAD=0",
        "OLLAMA_MODELS=/var/lib/ollama/models",
    ):
        assert expected in ollama
    ollama_ro = next(line for line in ollama.splitlines() if line.startswith("ReadOnlyPaths="))
    assert "/dev/shm" not in ollama_ro

    # The notes vault: only sidekick and syncthing can open it, and only syncthing holds its keys.
    for name, content in units.items():
        hidden = next(line for line in content.splitlines() if line.startswith("InaccessiblePaths="))
        if name not in ("sidekick.service", "syncthing.service"):
            assert "-/var/lib/sidekick-vault " in hidden, name
        if name != "syncthing.service":
            assert "-/var/lib/syncthing " in hidden, name
    assert "ReadWritePaths=/var/lib/sidekick /var/lib/sidekick-vault\n" in sidekick
    assert "NOTES_DIR=/var/lib/sidekick-vault " in sidekick
    syncthing = units["syncthing.service"]
    for expected in ("User=syncthing", "--gui-address=127.0.0.1:8384", "--no-default-folder", "STNOUPGRADE=1",
                     "ReadWritePaths=/var/lib/syncthing /var/lib/sidekick-vault\n"):
        assert expected in syncthing

    bridge = units["protonbridge.service"]
    for expected in (
        "User=protonbridge",
        "ExecStart=/usr/bin/protonmail-bridge --noninteractive",
        "StateDirectory=protonbridge protonbridge/tmp",
        "StateDirectoryMode=0700",
        "Environment=TMPDIR=/var/lib/protonbridge/tmp",
        "PrivateTmp=yes",
        "GNUPGHOME=/var/lib/protonbridge/.gnupg",
        "PASSWORD_STORE_DIR=/var/lib/protonbridge/.password-store",
    ):
        assert expected in bridge
    bridge_ro = next(line for line in bridge.splitlines() if line.startswith("ReadOnlyPaths="))
    assert "/tmp" not in bridge_ro
    assert "/var/tmp" not in bridge_ro


def test_ollama_device_allow_lists_gpu_without_globs():
    from pathlib import Path
    unit = (Path(__file__).resolve().parents[1] / "ollama.service").read_text()
    allows = [line.split("=", 1)[1].split()[0] for line in unit.splitlines() if line.startswith("DeviceAllow=")]
    assert not any("*" in path for path in allows), allows
    assert {"/dev/nvidia0", "/dev/nvidiactl", "/dev/nvidia-uvm"} <= set(allows)


def test_lockdown_dev_keeps_ubuntus_rootlesskit_profile_only(run_lockdown_dev):
    # Two AppArmor profiles for /usr/bin/rootlesskit make its self re-exec fail with EACCES.
    res, _etc_apt, apparmor_dir, _dev_home, log_file = run_lockdown_dev(
        "docker.list",
        "deb https://download.docker.com/linux/ubuntu resolute stable\n",
        resolute_available=True,
        resolute_pattern="resolute",
        shipped_profile=True,
    )
    assert res.returncode == 0, res.stderr
    assert (apparmor_dir / "rootlesskit").exists()
    assert not (apparmor_dir / "usr.bin.rootlesskit").exists()
    assert f"apparmor_parser -R {apparmor_dir / 'usr.bin.rootlesskit'}" in log_file.read_text()
