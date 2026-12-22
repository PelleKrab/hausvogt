import subprocess
from pathlib import Path

import pytest


@pytest.fixture
def uv_preflight():
    installer = Path(__file__).resolve().parents[1] / 'install.sh'
    # Run the installer preflight alone so the test needs no root or host changes.
    checks = installer.read_text().split('root_owned_path() {', 1)[1]
    checks = checks.split('\nif "$install_driver"; then', 1)[0]
    return '''
set -euo pipefail
APP=hausvogt
uv=$1
uv_owner=$2
bin_mode=$3
dev_tuning=keep
stat() {
    local mode
    case "$4" in
        "$uv")
            mode=$(command stat -c '%a' -- "$uv") || return
            printf '%s %s\\n' "$uv_owner" "$mode"
            ;;
        /usr/local/bin) printf '0 %s\\n' "$bin_mode" ;;
        *) printf '0 755\\n' ;;
    esac
}
root_owned_path() {''' + checks


@pytest.mark.parametrize(('owner', 'mode', 'bin_mode', 'kind', 'accepted'), [
    ('0', 0o755, '755', 'file', True),
    ('1000', 0o755, '755', 'file', False),
    ('0', 0o775, '755', 'file', False),
    ('0', 0o757, '755', 'file', False),
    ('0', 0o644, '755', 'file', False),
    ('0', 0o755, '775', 'file', False),
    ('0', 0o755, '755', 'symlink', False),
    ('0', 0o755, '755', 'directory', False),
    ('0', 0o755, '755', 'missing', False),
])
def test_installer_requires_trusted_uv(uv_preflight, tmp_path, owner, mode, bin_mode, kind, accepted):
    uv = tmp_path / 'uv'
    if kind == 'file':
        uv.touch()
        uv.chmod(mode)
    elif kind == 'symlink':
        target = tmp_path / 'target'
        target.touch(mode=0o755)
        uv.symlink_to(target)
    elif kind == 'directory':
        uv.mkdir()

    result = subprocess.run(
        ['/bin/bash', '-c', uv_preflight, 'uv-preflight', str(uv), owner, bin_mode],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == (0 if accepted else 1), result.stderr
    if not accepted:
        assert 'requires a root-owned, executable regular file at /usr/local/bin/uv' in result.stderr
        assert 'https://github.com/astral-sh/uv/releases' in result.stderr
        assert 'sha256sum -c' in result.stderr


def test_install_security_invariants_static():
    repo_root = Path(__file__).resolve().parents[2]
    install_text = (repo_root / 'deploy' / 'install.sh').read_text()
    model_text = (repo_root / 'deploy' / 'ollama-models.sh').read_text()
    security_text = (repo_root / 'docs' / 'SECURITY.md').read_text()

    # 1. No root write/chown/chmod/install into $dev_home, and no /home/dev/.local/ollama binary copy.
    assert 'runuser -u dev -- tee "$dev_home/.config/environment.d/docker.conf"' in install_text
    assert 'chown dev:dev' not in install_text
    assert 'chmod 0644 "$dev_home' not in install_text
    assert 'install -d -o dev' not in install_text
    assert '/home/dev/.local/ollama' not in install_text

    # 2. Pinned Ollama release + sha256sum.txt + fresh registry manifests + O_NOFOLLOW blob copy.
    assert '0.40.21' in install_text
    assert 'ollama-linux-amd64.tar.zst' in install_text
    assert 'sha256sum.txt' in install_text
    assert 'https://registry.ollama.ai/v2/library' in install_text
    assert 'Accept: application/vnd.docker.distribution.manifest.v2+json' in model_text
    assert 'gemma4:26b' in install_text
    assert 'qwen3:8b' in install_text
    assert 'nomic-embed-text:latest' in install_text
    assert 'O_NOFOLLOW' in model_text
    assert 'S_ISREG' in model_text
    assert 'src_manifest' not in model_text

    # 3. deb822 .sources support, backup, and normal apt-get update.
    assert 'Dir::Etc::sourcelist' not in install_text
    assert '*.sources' in install_text
    assert 'Enabled:' in install_text
    assert 'Suites:' in install_text
    assert '.bak' in install_text

    # 4. docs/SECURITY.md documents GPU residual risk and mitigation.
    assert '/dev/nvidia*' in security_text
    assert 'side channel' in security_text.lower()
    assert 'residual risk' in security_text.lower()

    # 5. protonbridge user is ensured unconditionally for sidekick-nft.conf, and symlink checks exist.
    assert 'ensure_system_user protonbridge /nonexistent "$nologin"' in install_text
    assert 'O_NOFOLLOW' in model_text
    assert 'Refusing symlink at' in install_text


@pytest.mark.parametrize('tamper', ['none', 'bad_hash', 'missing_entry'])
def test_ollama_binary_download_and_verify(tmp_path, tamper, mock_install_sh):
    installer = Path(__file__).resolve().parents[1] / 'install.sh'
    text = installer.read_text()
    block = text.split('# Install pinned Ollama release system-wide into root-owned /opt/ollama.\n', 1)[1]
    block = block.split('\n# Fetch fresh registry manifests', 1)[0]

    # Build a valid tar.zst archive with bin/ollama and lib/ollama/libtest.so.
    src_tree = tmp_path / 'src'
    (src_tree / 'bin').mkdir(parents=True)
    (src_tree / 'lib' / 'ollama').mkdir(parents=True)
    (src_tree / 'bin' / 'ollama').write_text('#!/bin/sh\necho ok\n')
    (src_tree / 'lib' / 'ollama' / 'libtest.so').write_text('so')
    archive = tmp_path / 'ollama-linux-amd64.tar.zst'
    subprocess.run(['tar', '--zstd', '-cf', str(archive), '-C', str(src_tree), 'bin', 'lib'], check=True)

    import hashlib
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    sha_file = tmp_path / 'sha256sum.txt'
    if tamper == 'none':
        sha_file.write_text(f'{digest}  ollama-linux-amd64.tar.zst\n')
    elif tamper == 'bad_hash':
        sha_file.write_text(f'{"0" * 64}  ollama-linux-amd64.tar.zst\n')
    else:
        sha_file.write_text(f'{digest}  other-file.tar.gz\n')

    ollama_dir = tmp_path / 'opt_ollama'
    harness = f'''
set -euo pipefail
ollama_dir={str(ollama_dir)!r}
ollama_release_url="https://example.invalid"
root_owned_path() {{ return 0; }}
{mock_install_sh}
chown() {{ :; }}
chmod() {{ if [[ "$*" == *"a-w"* ]]; then return 0; fi; command chmod "$@"; }}
curl() {{
    local out="" url=""
    while (( $# > 0 )); do
        case "$1" in
            -o) out="$2"; shift 2 ;;
            --proto) shift 2 ;;
            -*) shift ;;
            *) url="$1"; shift ;;
        esac
    done
    if [[ "$url" == *"/ollama-linux-amd64.tar.zst" ]]; then
        cp -- {str(archive)!r} "$out"
    elif [[ "$url" == *"/sha256sum.txt" ]]; then
        cp -- {str(sha_file)!r} "$out"
    else
        return 1
    fi
}}
{block}
'''
    res = subprocess.run(['/bin/bash', '-c', harness], capture_output=True, text=True, check=False)
    if tamper == 'none':
        assert res.returncode == 0, res.stderr
        assert (ollama_dir / 'bin' / 'ollama').is_file()
        assert (ollama_dir / 'lib' / 'ollama' / 'libtest.so').is_file()
    else:
        assert res.returncode != 0
        assert not (ollama_dir / 'bin' / 'ollama').exists()


def test_ollama_models_staging_and_cache_verification(tmp_path):
    import hashlib
    import json

    lib = (Path(__file__).resolve().parents[1] / 'ollama-models.sh').read_text()
    # Keep the real storage operations and substitute only the account lookup.
    lib = lib.replace('owner = pwd.getpwnam("ollama")', 'owner = None')
    lib = lib.replace('uid, gid = owner.pw_uid, owner.pw_gid', 'uid, gid = os.geteuid(), os.getegid()')

    # Prepare registry blobs and manifests.
    blobs = {
        'cfg_gemma': b'gemma-config',
        'layer_ok': b'cached-valid-layer',
        'layer_corrupt': b'registry-real-corrupt-layer',
        'layer_symlink': b'registry-real-symlink-layer',
        'cfg_qwen': b'qwen-config',
    }
    hashes = {k: hashlib.sha256(v).hexdigest() for k, v in blobs.items()}

    registry_dir = tmp_path / 'registry'
    registry_dir.mkdir()
    for name, content in blobs.items():
        (registry_dir / f'sha256:{hashes[name]}').write_bytes(content)

    manifests = {
        'gemma4/manifests/26b': {
            'config': {'digest': f'sha256:{hashes["cfg_gemma"]}'},
            'layers': [
                {'digest': f'sha256:{hashes["layer_ok"]}'},
                {'digest': f'sha256:{hashes["layer_corrupt"]}'},
                {'digest': f'sha256:{hashes["layer_symlink"]}'},
            ],
        },
        'qwen3/manifests/8b': {
            'config': {'digest': f'sha256:{hashes["cfg_qwen"]}'},
            'layers': [{'digest': f'sha256:{hashes["layer_ok"]}'}],
        },
    }

    # Prepare dev cache with: 1 valid blob, 1 corrupted blob, 1 symlink blob, and a poisoned manifest.
    dev_cache = tmp_path / 'dev_models'
    (dev_cache / 'blobs').mkdir(parents=True)
    (dev_cache / 'manifests' / 'registry.ollama.ai' / 'library' / 'gemma4').mkdir(parents=True)
    (dev_cache / 'manifests' / 'registry.ollama.ai' / 'library' / 'gemma4' / '26b').write_text('{"poison": true}')

    (dev_cache / 'blobs' / f'sha256-{hashes["layer_ok"]}').write_bytes(blobs['layer_ok'])
    (dev_cache / 'blobs' / f'sha256-{hashes["layer_corrupt"]}').write_bytes(b'tampered-bytes')
    secret = tmp_path / 'secret.txt'
    secret.write_text('SECRET_DATA')
    (dev_cache / 'blobs' / f'sha256-{hashes["layer_symlink"]}').symlink_to(secret)

    ollama_state = tmp_path / 'var_lib_ollama'
    curl_log = tmp_path / 'curl.log'
    manifest_dir = tmp_path / 'manifests_src'
    (manifest_dir / 'gemma4' / 'manifests').mkdir(parents=True)
    (manifest_dir / 'qwen3' / 'manifests').mkdir(parents=True)
    (manifest_dir / 'gemma4' / 'manifests' / '26b').write_text(json.dumps(manifests['gemma4/manifests/26b']))
    (manifest_dir / 'qwen3' / 'manifests' / '8b').write_text(json.dumps(manifests['qwen3/manifests/8b']))

    mock_download = f'''
ollama_registry_download() {{
    shift
    local out="" url=""
    while (( $# > 0 )); do
        case "$1" in
            -o) out="$2"; shift 2 ;;
            --max-time|--max-filesize|--connect-timeout|--speed-limit|--speed-time|-H) shift 2 ;;
            -*) shift ;;
            *) url="$1"; shift ;;
        esac
    done
    echo "$url" >> "$CURL_LOG"
    rel="${{url#https://registry.ollama.ai/v2/library/}}"
    if [[ "$rel" == *"/manifests/"* ]]; then
        cp -- {str(manifest_dir)!r}/"$rel" "$out"
    elif [[ "$rel" == *"/blobs/"* ]]; then
        digest="${{rel##*/blobs/}}"
        cp -- {str(registry_dir)!r}/"$digest" "$out"
    else
        return 1
    fi
}}
'''
    ollama_state.mkdir(mode=0o700)
    harness = f'''
set -euo pipefail
umask 077
CURL_LOG={str(curl_log)!r}
{lib}
{mock_download}
ollama_stage_models install {str(ollama_state)!r} https://registry.ollama.ai/v2/library \
    {str(dev_cache)!r} gemma4:26b qwen3:8b
'''
    res = subprocess.run(['/bin/bash', '-c', harness], capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stderr

    # Valid cached blob should NOT be downloaded from registry.
    fetched = curl_log.read_text()
    assert f'blobs/sha256:{hashes["layer_ok"]}' not in fetched
    # Corrupted and symlinked blobs MUST be downloaded from registry.
    assert f'blobs/sha256:{hashes["layer_corrupt"]}' in fetched
    assert f'blobs/sha256:{hashes["layer_symlink"]}' in fetched

    # Installed blobs and manifests must match registry content, not tampered/symlinked/poisoned data.
    for k, content in blobs.items():
        installed_blob = ollama_state / 'models' / 'blobs' / f'sha256-{hashes[k]}'
        assert installed_blob.read_bytes() == content
    installed_manifest = ollama_state / 'models' / 'manifests' / 'registry.ollama.ai' / 'library' / 'gemma4' / '26b'
    assert json.loads(installed_manifest.read_text()) == manifests['gemma4/manifests/26b']

    # A rerun with current manifests and installed blobs downloads no blobs.
    curl_log.write_text('')
    res = subprocess.run(['/bin/bash', '-c', harness], capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stderr
    assert '/blobs/' not in curl_log.read_text()
    # A blob replaced by a symlink is not trusted: that model is staged again.
    qwen_cfg = ollama_state / 'models' / 'blobs' / f'sha256-{hashes["cfg_qwen"]}'
    qwen_cfg.unlink()
    qwen_cfg.symlink_to(secret)
    curl_log.write_text('')
    res = subprocess.run(['/bin/bash', '-c', harness], capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stderr
    assert curl_log.read_text().count('/blobs/') == 1 and qwen_cfg.read_bytes() == blobs['cfg_qwen']


def test_ollama_state_rejects_symlinks(tmp_path):
    installer = Path(__file__).resolve().parents[1] / 'install.sh'
    text = installer.read_text()
    block = text.split('if [[ -L "$ollama_state" ]]; then', 1)[1]
    block = 'if [[ -L "$ollama_state" ]]; then' + block.split('\n# Disable dev\'s user-level Ollama service', 1)[0]

    target_dir = tmp_path / 'victim'
    target_dir.mkdir()
    ollama_state = tmp_path / 'var_lib_ollama'
    ollama_state.symlink_to(target_dir)

    harness = f'''
set -euo pipefail
ollama_state={str(ollama_state)!r}
ollama_models_src={str(tmp_path / "empty")!r}
ollama_registry_url="https://example.invalid"
{block}
'''
    res = subprocess.run(['/bin/bash', '-c', harness], capture_output=True, text=True, check=False)
    assert res.returncode != 0
    assert 'Refusing symlink' in res.stderr


@pytest.mark.parametrize('mode', ['plain', 'opt-in', 'upgrade'])
def test_workspace_installer_flag(tmp_path, mode, mock_install_sh):
    repo = Path(__file__).resolve().parents[2]
    installer = repo / 'deploy/install.sh'
    source = installer.read_text()
    help_result = subprocess.run(['/bin/bash', str(installer), '--help'], capture_output=True, text=True, check=True)
    assert '--workspace' in help_result.stdout
    parse = 'app_name=""\ninstall_driver=false' + source.split('\ninstall_driver=false', 1)[1].split('if (( EUID', 1)[0]
    provision = 'workspace_enabled=false' + source.split('\nworkspace_enabled=false', 1)[1].split(
        '# Install pinned Ollama', 1)[0]
    provision = provision.replace('/var/lib/$APP-workspace', '$test_root/state').replace(
        '/etc/systemd/system/', '$test_root/units/')
    units = source[source.index('if "$workspace_enabled"; then\n    render_template "$repo/deploy/app-workspace.socket"'):].split('# --bench-model', 1)[0]
    units = units.replace('/etc/systemd/system/', '$test_root/units/')
    activate = source[source.index('if "$install_workspace"; then\n    systemctl'):].split('if "$install_bridge"', 1)[0]
    harness = '''
set -euo pipefail
repo=$1
test_root=$2
shift 2
APP=sidekick
legacy_env='"LOW_FOLDER=Folders/Sidekick Low" NOTES_FOLDER=Sidekick '
config_dir=$test_root/config
nologin=/usr/sbin/nologin
mkdir -p "$config_dir" "$test_root/units"
ensure_system_user() { printf 'user %s\\n' "$*"; }
root_owned_path() { return 0; }
setfacl() { printf 'acl %s\\n' "$*"; }
chown() { :; }
systemctl() { printf 'systemctl %s\\n' "$*"; }
''' + mock_install_sh + '''
render_template() (
    local src="$1" dst="$2" mode="${3:-0644}" tmp
    tmp=$(mktemp "${dst%/*}/.${APP}-render.XXXXXXXX")
    trap 'rm -f -- "$tmp"' EXIT
    sed -e "s|@APP@|$APP|g" -e "s|@LEGACY_ENV@|$legacy_env|g" -- "$src" > "$tmp"
    chmod "$mode" -- "$tmp"
    mv -Tf -- "$tmp" "$dst"
)
''' + parse + provision + units + activate
    config = tmp_path / 'config/workspace.env'
    if mode == 'upgrade':
        (tmp_path / 'units').mkdir()
        (tmp_path / 'units/sidekick-workspace.socket').touch()
        config.parent.mkdir()
        config.write_text('WORKSPACE_WEB_HOSTS=docs.example\n')
    flags = ['--workspace'] if mode == 'opt-in' else []
    result = subprocess.run(['/bin/bash', '-c', harness, 'workspace-install', str(repo), str(tmp_path), *flags],
                            capture_output=True, text=True, check=True)
    if mode == 'plain':
        assert result.stdout == ''
        assert not config.exists() and not (tmp_path / 'state').exists()
        assert not list((tmp_path / 'units').iterdir())
        return
    assert 'user sidekick-ws /nonexistent /usr/sbin/nologin' in result.stdout
    assert 'acl -m u:sidekick:--x' in result.stdout
    assert (tmp_path / 'state/files').stat().st_mode & 0o777 == 0o700
    assert (tmp_path / 'config/workspace-nft.d/workspace.conf').is_file()
    assert {path.name for path in (tmp_path / 'units').iterdir()} == {
        'sidekick-workspace.socket', 'sidekick-workspace.service', 'sidekick.service.d',
    }
    assert 'RestrictAddressFamilies=AF_UNIX' in (tmp_path / 'units/sidekick.service.d/workspace.conf').read_text()
    for unit in ('sidekick-workspace.service', 'sidekick.service.d/workspace.conf'):
        assert 'Environment=WORKSPACE_STATE_DIR=/var/lib/sidekick-workspace' in (
            tmp_path / 'units' / unit
        ).read_text().splitlines()
    assert 'systemctl try-restart sidekick-workspace.service' in result.stdout
    if mode == 'opt-in':
        assert 'systemctl enable --now sidekick-workspace.socket' in result.stdout
        assert 'WORKSPACE_WEB_HOSTS=\n' in config.read_text()
    else:
        assert 'systemctl enable' not in result.stdout
        assert config.read_text() == 'WORKSPACE_WEB_HOSTS=docs.example\n'


def _render_deploy_templates(app_name, render_template):
    deploy_dir = Path(__file__).resolve().parents[1]
    templates = [
        'app.service',
        'app-nft.service',
        'app-nft.conf',
        'app-workspace.socket',
        'app-workspace.service',
        'app.service.d/workspace.conf',
        'app-tune',
        'workspace-nft.conf',
        'egress-proxy.service',
        'egress-proxy.socket',
        'egress-proxy-workspace.socket',
        'ollama.service',
        'model-gateway.service',
        'protonbridge.service',
        'signal.service',
        'syncthing.service',
    ]
    return {rel: render_template((deploy_dir / rel).read_text(), app_name) for rel in templates}


def test_app_name_detection_and_override(tmp_path):
    installer = Path(__file__).resolve().parents[1] / 'install.sh'
    source = installer.read_text()
    parse = 'app_name=""\ninstall_driver=false' + source.split('\ninstall_driver=false', 1)[1].split('if (( EUID', 1)[0]
    detect = 'if [[ -n "$app_name" ]]; then' + source.split('if [[ -n "$app_name" ]]; then', 1)[1].split(
        'legacy_env=""', 1)[0]
    legacy_env = tmp_path / 'sidekick.env'
    detect = detect.replace('/etc/sidekick/sidekick.env', str(legacy_env))

    def run_detect(*args):
        return subprocess.run(
            ['/bin/bash', '-c', f'set -euo pipefail\n{parse}\n{detect}\nprintf "%s\\n" "$APP"', 'detect', *args],
            capture_output=True, text=True, check=False,
        )

    assert run_detect().stdout.strip() == 'hausvogt'
    legacy_env.touch()
    assert run_detect().stdout.strip() == 'sidekick'
    assert run_detect('--app-name', 'custom-app').stdout.strip() == 'custom-app'
    for bad in ('Bad', 'a', '1abc', 'a_b', 'a' * 32, ''):
        assert run_detect('--app-name', bad).returncode == 2


def test_rendered_units_legacy_sidekick_preserves_hardening(render_template):
    rendered = _render_deploy_templates('sidekick', render_template)
    assert 'ListenStream=127.0.0.1:18765' in rendered['egress-proxy.socket']
    assert 'FileDescriptorName=egress-proxy' in rendered['egress-proxy.socket']
    assert 'Sockets=egress-proxy.socket egress-proxy-workspace.socket' in rendered['egress-proxy.service']
    app_service = rendered['app.service'].splitlines()
    assert 'User=sidekick' in app_service
    assert 'Group=sidekick' in app_service
    assert 'WorkingDirectory=/opt/sidekick/current' in app_service
    assert 'StateDirectory=sidekick' in app_service
    assert 'EnvironmentFile=/etc/sidekick/sidekick.env' in app_service
    assert 'LogNamespace=sidekick' in app_service
    assert 'ReadWritePaths=/var/lib/sidekick /var/lib/sidekick-vault' in app_service
    assert (
        'ExecStart=/usr/bin/env DATA_DIR=/var/lib/sidekick NOTES_DIR=/var/lib/sidekick-vault '
        'TMPDIR=/var/lib/sidekick HTTPS_PROXY=http://127.0.0.1:18765 '
        'HTTP_PROXY=http://127.0.0.1:18765 NO_PROXY=localhost,127.0.0.1,::1 '
        'PYTHONDONTWRITEBYTECODE=1 "LOW_FOLDER=Folders/Sidekick Low" NOTES_FOLDER=Sidekick '
        '/opt/sidekick/current/.venv/bin/hausvogt run'
    ) in app_service
    for line in ('NoNewPrivileges=yes', 'ProtectSystem=strict', 'PrivateUsers=yes', 'MemoryDenyWriteExecute=yes'):
        assert line in app_service

    assert 'ExecStart=/usr/sbin/nft -f /etc/sidekick/sidekick-nft.conf' in rendered['app-nft.service']
    assert 'ExecStop=/usr/sbin/nft delete table inet sidekick' in rendered['app-nft.service']
    assert 'table inet sidekick {' in rendered['app-nft.conf']
    assert 'meta skuid "sidekick" jump sidekick_out' in rendered['app-nft.conf']
    assert 'ListenStream=/var/lib/sidekick-workspace/workspace.sock' in rendered['app-workspace.socket']
    assert 'SocketUser=sidekick-ws' in rendered['app-workspace.socket']
    assert 'ExecStart=/opt/sidekick/current/.venv/bin/python -IB -m hausvogt.workspace_service' in rendered['app-workspace.service']
    assert 'RestrictAddressFamilies=AF_UNIX' in rendered['app.service.d/workspace.conf']
    assert 'meta skuid "sidekick-ws" accept' in rendered['workspace-nft.conf']


def test_rendered_units_hausvogt_has_no_sidekick(render_template):
    rendered = _render_deploy_templates('hausvogt', render_template)
    for name, content in rendered.items():
        assert 'sidekick' not in content.lower(), f'Found sidekick in {name}'
    app_service = rendered['app.service']
    assert 'LOW_FOLDER' not in app_service
    assert 'NOTES_FOLDER' not in app_service
    assert 'PYTHONDONTWRITEBYTECODE=1 /opt/hausvogt/current/.venv/bin/hausvogt run' in app_service
    assert 'User=hausvogt' in app_service
    assert 'LogNamespace=hausvogt' in app_service
    assert 'table inet hausvogt {' in rendered['app-nft.conf']


def test_bash_syntax_all_scripts():
    deploy_dir = Path(__file__).resolve().parents[1]
    for name in ('install.sh', 'debug-access.sh', 'signal-setup.sh', 'syncthing-setup.sh', 'ollama-models.sh', 'app-tune'):
        res = subprocess.run(['/bin/bash', '-n', str(deploy_dir / name)], capture_output=True, text=True, check=False)
        assert res.returncode == 0, f'{name}: {res.stderr}'


def test_debug_snapshot_redacts_mail_folder_addresses(tmp_path, monkeypatch):
    import imaplib
    import socket
    import sys
    from unittest.mock import Mock

    script = Path(__file__).resolve().parents[1] / 'debug-access.sh'
    # Run the snapshot's Python against a mock mailbox without installing the timer.
    python = script.read_text().split("<<'PY'", 1)[1].split('\n', 1)[1].split('\nPY\n', 1)[0]
    env = tmp_path / 'test.env'
    env.write_text('IMAP_USER=test\nIMAP_PASSWORD=test\n')
    imap = Mock()
    imap.list.return_value = ('OK', [b'() "/" "Projects/person@example.test"'])
    imap.status.return_value = ('OK', [b'"Projects/person@example.test" (MESSAGES 4 UNSEEN 2)'])
    imap.uid.return_value = ('OK', [b''])
    monkeypatch.setattr(imaplib, 'IMAP4', Mock(return_value=imap))
    monkeypatch.setattr(socket, 'setdefaulttimeout', Mock())
    monkeypatch.setattr(sys, 'argv', ['-', str(env), str(tmp_path), str(tmp_path), 'hausvogt'])

    exec(compile(python, str(script), 'exec'), {})

    state = (tmp_path / 'state.txt').read_text()
    assert '(MESSAGES 4 UNSEEN 2)  Projects/<email>' in state
    assert 'person@example.test' not in state
