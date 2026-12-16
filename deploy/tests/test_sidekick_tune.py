import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parents[1]
HELPER = DEPLOY / 'app-tune'
LIBRARY = DEPLOY / 'ollama-models.sh'


def run_functions(body, *args, library=LIBRARY):
    return subprocess.run(
        ['/bin/bash', '-p', '-c', 'source "$1"; source "$2"; shift 2\n' + body,
         'test-sidekick-tune', str(HELPER), str(library), *args],
        text=True, capture_output=True, check=False,
    )


def validate(*args):
    return run_functions('''
validate_tune_args "$@"
case "$1" in
    ollama-env) shift; if [[ "$1" != --reset ]]; then render_ollama_dropin "$@"; fi ;;
    gateway) shift; render_gateway_dropin "$@" ;;
esac
''', *args)


@pytest.mark.parametrize('setting', [
    'OLLAMA_FLASH_ATTENTION=0', 'OLLAMA_FLASH_ATTENTION=1',
    'OLLAMA_KV_CACHE_TYPE=f16', 'OLLAMA_KV_CACHE_TYPE=q8_0', 'OLLAMA_KV_CACHE_TYPE=q4_0',
    'OLLAMA_CONTEXT_LENGTH=2048', 'OLLAMA_CONTEXT_LENGTH=32768',
    'OLLAMA_NUM_PARALLEL=1', 'OLLAMA_NUM_PARALLEL=2',
    'OLLAMA_GPU_OVERHEAD=0', 'OLLAMA_GPU_OVERHEAD=2147483648',
    'OLLAMA_NEW_ENGINE=0', 'OLLAMA_NEW_ENGINE=1',
    'OLLAMA_MAX_LOADED_MODELS=1', 'OLLAMA_MAX_LOADED_MODELS=2',
])
def test_ollama_setting_allowlist_and_rendering(setting):
    result = validate('ollama-env', setting)
    assert result.returncode == 0, result.stderr
    assert result.stdout == f'[Service]\nEnvironment={setting}\n'


def test_multiple_ollama_settings_and_reset():
    result = validate('ollama-env', 'OLLAMA_NEW_ENGINE=1', 'OLLAMA_KV_CACHE_TYPE=q4_0')
    assert result.returncode == 0, result.stderr
    assert result.stdout == '[Service]\nEnvironment=OLLAMA_NEW_ENGINE=1\nEnvironment=OLLAMA_KV_CACHE_TYPE=q4_0\n'
    reset = validate('ollama-env', '--reset')
    assert (reset.returncode, reset.stdout) == (0, '')


@pytest.mark.parametrize('setting', [
    'OLLAMA_HOST=0.0.0.0', 'OLLAMA_ORIGINS=*', 'OLLAMA_MODELS=/tmp/models',
    'MemoryMax=infinity', 'MemoryHigh=50G', 'OLLAMA_DEBUG=1', 'PATH=/usr/bin',
    'OLLAMA_FLASH_ATTENTION=2', 'OLLAMA_NEW_ENGINE=true', 'OLLAMA_KV_CACHE_TYPE=q4_1',
    'OLLAMA_CONTEXT_LENGTH=2047', 'OLLAMA_CONTEXT_LENGTH=32769',
    'OLLAMA_CONTEXT_LENGTH=8192+1', 'OLLAMA_CONTEXT_LENGTH=0x4000',
    'OLLAMA_NUM_PARALLEL=0', 'OLLAMA_MAX_LOADED_MODELS=3',
    'OLLAMA_GPU_OVERHEAD=-1', 'OLLAMA_GPU_OVERHEAD=2147483649',
    'OLLAMA_GPU_OVERHEAD=18446744073709551616', 'OLLAMA_GPU_OVERHEAD=',
    'OLLAMA_KV_CACHE_TYPE=f16 /tmp/thing', 'OLLAMA_KV_CACHE_TYPE=../f16',
    'OLLAMA_FLASH_ATTENTION= 1', 'OLLAMA_FLASH_ATTENTION',
    'OLLAMA_FLASH_ATTENTION=1\n[Service]\nExecStart=/bin/sh',
    r'OLLAMA_FLASH_ATTENTION=1\n[Service]', 'OLLAMA_FLASH_ATTENTION\n=1',
    'OLLAMA_NEW_ENGINE=1\r', 'OLLAMA_NEW_ENGINE="1"',
])
def test_invalid_ollama_settings_are_rejected(setting):
    result = validate('ollama-env', setting)
    assert result.returncode == 2 and not result.stdout
    assert 'Invalid Ollama setting' in result.stderr


@pytest.mark.parametrize('args', [
    (), ('--render-only',), ('bogus',), ('status', '--extra'), ('ollama-env',),
    ('ollama-env', '--reset', 'OLLAMA_NEW_ENGINE=1'),
    ('ollama-env', 'OLLAMA_NEW_ENGINE=1', 'OLLAMA_NEW_ENGINE=0'),
    ('pull',), ('remove', 'foo:latest', 'bar:latest'), ('gateway',),
])
def test_rejects_unrecognized_command_forms(args):
    result = validate(*args)
    assert (result.returncode, result.stdout) == (2, '')
    assert 'Usage: @APP@-tune' in result.stderr


@pytest.mark.parametrize('model', [
    '../model:tag', 'model:../tag', '/model:tag', 'namespace/model:tag',
    'Upper:tag', 'model:Latest', 'http://registry.ollama.ai/model:tag',
    'model:tag@sha256:abc', 'model@sha256:abc', 'model:tag,other:tag',
    'model:\ntag', 'model:tag ', 'model:', ':tag', 'model', 'model:a:b',
    '_model:tag', 'model:-tag', 'a' * 65 + ':tag',
])
def test_bad_names_are_rejected_by_every_model_command(model):
    for args in (('pull', model), ('remove', model), ('gateway', '1', model)):
        result = validate(*args)
        assert (result.returncode, result.stdout) == (2, '')


@pytest.mark.parametrize('hours', ['0', '-1', '25', '1.5', '1h', '24\n', ' 1', '1+2', '999999999999'])
def test_invalid_gateway_hours(hours):
    assert validate('gateway', hours).returncode == 2


def test_valid_model_and_gateway_rendering():
    model = 'some-model_1:v1.2-q4_0'
    assert validate('pull', model).returncode == 0
    assert validate('remove', 'a' * 64 + ':' + '1' * 64).returncode == 0
    assert validate('status').returncode == 0
    default = validate('gateway', '1')
    assert default.returncode == 0, default.stderr
    assert default.stdout == '[Service]\nEnvironment=GATEWAY_MODELS=gemma4:26b\nRuntimeMaxSec=1h\n'
    extra = validate('gateway', '24', model, 'gemma4:26b', model)
    assert extra.returncode == 0, extra.stderr
    assert extra.stdout == f'[Service]\nEnvironment=GATEWAY_MODELS=gemma4:26b,{model}\nRuntimeMaxSec=24h\n'


@pytest.mark.parametrize(('setting', 'requested', 'refused'), [
    ('MODEL=my-model:q4_0', 'my-model:q4_0', True),
    (' MODEL = "library/My-Model:Q4_0" ', 'my-model:q4_0', True),
    ("MODEL='https://ollama.com/library/my-model'", 'my-model:latest', True),
    ('MODEL=sha256-' + 'a' * 64, 'my-model:latest', True),
    ('MODEL=my-model:\\\nq4_0', 'my-model:q4_0', True),
    ('MODEL=my-model:other', 'my-model:q4_0', False),
    ('MODEL=other-namespace/my-model:q4_0', 'my-model:q4_0', False),
    ('# MODEL=my-model:q4_0', 'my-model:q4_0', False),
])
def test_remove_checks_model_without_printing_env(tmp_path, setting, requested, refused):
    env = tmp_path / 'sidekick.env'
    env.write_text(f'IMAP_PASSWORD=secret-test-value\n{setting}\n')
    result = run_functions('protect_configured_model "$@"', str(env), requested)
    assert (result.returncode != 0) == refused
    assert 'secret-test-value' not in result.stdout + result.stderr
    assert requested not in result.stdout + result.stderr


def test_helper_ignores_bash_startup_and_caller_paths(tmp_path):
    helper = HELPER.read_text()
    assert helper.startswith('#!/usr/bin/env -S -i /bin/bash -p\n')
    assert '/home' not in helper and str(DEPLOY.parent) not in helper
    assert '/home' not in LIBRARY.read_text() and str(DEPLOY.parent) not in LIBRARY.read_text()
    assert re.findall(r'^\s*source (.+)$', helper, re.MULTILINE) == ['"$library"']
    assert 'local -r library=/usr/local/lib/@APP@/ollama-models.sh' in helper

    # Exercise the real shebang, replacing main with a side-effect-free probe.
    probe = tmp_path / 'sidekick-tune'
    script, _ = helper.rsplit('\nif [[', 1)
    probe.write_text(script + '\nprintf "%s\\n" "$PATH" "${BASH_ENV-unset}" "${OLLAMA_MODELS_SRC-unset}"\n')
    probe.chmod(0o755)
    startup = tmp_path / 'bash-startup'
    startup.write_text('printf "unexpected startup\\n"; exit 99\n')
    result = subprocess.run(
        [str(probe)], env={**os.environ, 'PATH': str(tmp_path), 'BASH_ENV': str(startup),
                           'OLLAMA_MODELS_SRC': str(tmp_path)},
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == '/usr/sbin:/usr/bin:/sbin:/bin\nunset\nunset\n'


def test_tuning_sudoers_rule(tmp_path):
    installer = (DEPLOY / 'install.sh').read_text()
    expected_template = 'dev ALL=(root) NOPASSWD: /usr/local/sbin/$APP-tune'
    assert re.findall(r'^\s*printf \'%s\\n\' "(.*NOPASSWD:.*)"', installer, re.MULTILINE) == [expected_template]
    visudo = shutil.which('visudo') or '/usr/sbin/visudo'
    if not Path(visudo).exists():
        pytest.skip('visudo is unavailable')
    for app_name in ('sidekick', 'hausvogt'):
        rule = tmp_path / f'{app_name}-tune'
        rule.write_text(f'dev ALL=(root) NOPASSWD: /usr/local/sbin/{app_name}-tune\n')
        rule.chmod(0o440)
        result = subprocess.run([visudo, '-cf', str(rule)], capture_output=True, text=True, check=False)
        assert result.returncode == 0, result.stderr


def test_benchmark_gateway_precedence():
    installer = (DEPLOY / 'install.sh').read_text()
    helper = HELPER.read_text()
    assert 'models.conf' < 'tune.conf'  # systemd applies drop-ins in filename order.
    assert 'model-gateway.service.d/tune.conf' in helper
    assert 'Replacing the tuned gateway settings with --bench-model settings.' in installer
    assert 'rm -f -- "$gateway_dropin/tune.conf"' in installer


@pytest.fixture
def model_store(tmp_path):
    # Use the test user's identity for the Ollama store.
    source = LIBRARY.read_text().replace(
        'uid, gid = owner.pw_uid, owner.pw_gid', 'uid, gid = os.geteuid(), os.getegid()',
    ).replace('owner = pwd.getpwnam("ollama")', 'owner = None')
    library = tmp_path / 'ollama-models.sh'
    library.write_text(source)
    state = tmp_path / 'ollama'
    (state / 'models' / 'blobs').mkdir(parents=True)
    for directory in [state, *state.rglob('*')]:
        directory.chmod(0o700)
    return state, library


@pytest.mark.parametrize('problem', ['none', 'too-large', 'no-reserve', 'bad-digest', 'bad-blob'])
def test_pull_preflight_and_verified_publish(tmp_path, model_store, problem):
    state, library = model_store
    blob = tmp_path / 'blob'
    content = b'ollama test blob'
    blob.write_bytes(b'tampered bytes' if problem == 'bad-blob' else content)
    digest = hashlib.sha256(content).hexdigest()
    size = len(content)
    manifest = tmp_path / 'manifest'
    manifest.write_text(json.dumps({
        'config': {'digest': f'sha256:{digest}', 'size': size},
        'layers': [{
            'digest': '../bad' if problem == 'bad-digest' else f'sha256:{digest}',
            'size': 30 * 1024**3 + 1 if problem == 'too-large' else size,
        }],
    }))
    available = str(20 * 1024**3 + 2 * size - (problem == 'no-reserve'))
    result = run_functions('''
test_state="$1" test_manifest="$2" test_blob="$3" test_available="$4"
df() { printf 'Avail\\n%s\\n' "$test_available"; }
ollama_registry_download() {
    local limit="$1" destination="${@: -2:1}" url="${@: -1}"
    case "$url" in
        https://registry.ollama.ai/v2/library/test/manifests/latest) cp "$test_manifest" "$destination" ;;
        https://registry.ollama.ai/v2/library/test/blobs/sha256:*)
            printf 'BLOB LIMIT %s\\n' "$limit"
            cp "$test_blob" "$destination"
            ;;
        *) return 1 ;;
    esac
}
ollama_stage_models pull "$test_state" https://registry.ollama.ai/v2/library '' test:latest
''', str(state), str(manifest), str(blob), available, library=library)
    installed = state / 'models' / 'manifests' / 'registry.ollama.ai' / 'library' / 'test' / 'latest'
    assert not list(tmp_path.glob('.ollama-stage.*'))
    if problem == 'none':
        assert result.returncode == 0, result.stderr
        assert installed.read_bytes() == manifest.read_bytes()
        assert (state / 'models' / 'blobs' / f'sha256-{digest}').read_bytes() == content
        assert f'BLOB LIMIT {size}' in result.stdout
    else:
        assert result.returncode == 1
        assert not installed.exists()
        assert ('BLOB LIMIT' in result.stdout) == (problem == 'bad-blob')


def test_local_v2_manifest_lookup_and_removal(model_store):
    state, library = model_store
    model_root = state / 'models'
    blobs = model_root / 'blobs'
    data = b'ollama config'
    digest = hashlib.sha256(data).hexdigest()
    (blobs / f'sha256-{digest}').write_bytes(data)
    manifest = json.dumps({'config': {'digest': f'sha256:{digest}', 'size': len(data)}, 'layers': []})
    manifest_digest = hashlib.sha256(manifest.encode()).hexdigest()
    manifest_blob = blobs / f'sha256-{manifest_digest}'
    manifest_blob.write_text(manifest)
    name = model_root / 'manifests-v2' / 'ollama.com' / 'library' / 'test' / 'latest'
    name.parent.mkdir(parents=True)
    for path in [manifest_blob, blobs / f'sha256-{digest}']:
        path.chmod(0o640)
    for directory in name.parents:
        if directory == model_root:
            break
        directory.chmod(0o700)
    name.symlink_to(f'../../../../blobs/{manifest_blob.name}')
    assert run_functions('ollama_model_store present "$@"', str(state), 'test:latest', library=library).returncode == 0
    status = run_functions('ollama_model_store list "$@"', str(state), library=library)
    assert status.returncode == 0 and 'test:latest\t' in status.stdout
    removed = run_functions('ollama_model_store remove "$@"', str(state), 'test:latest', library=library)
    assert removed.returncode == 0, removed.stderr
    assert manifest_blob.exists() and not name.is_symlink()


@pytest.mark.parametrize('minutes', ['1', '30', '1440', '0010'])
def test_valid_metrics_minutes(minutes):
    result = validate('metrics', minutes)
    assert (result.returncode, result.stdout, result.stderr) == (0, '', '')


@pytest.mark.parametrize('args', [
    (), ('15', 'extra'), ('0',), ('1441',), ('+1',), ('-1',), ('1.5',),
    ('1m',), ('1 2',), (' 1',), ('1\n',), ('1+2',), ('--since=1',),
    ('１２',), ('999999999999',),
])
def test_invalid_metrics_minutes(args):
    result = validate('metrics', *args)
    assert (result.returncode, result.stdout) == (2, '')
    assert 'Metrics minutes must be an integer from 1 to 1440.' in result.stderr


def test_gateway_embeds_only_with_embedding_models_on_cpu():
    import importlib.util
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.error import HTTPError
    from urllib.request import Request, urlopen

    seen = []

    class Upstream(BaseHTTPRequestHandler):
        def do_POST(self):
            seen.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    os.environ["GATEWAY_MODELS"] = "gemma4:26b,nomic-embed-text:latest"
    try:
        spec = importlib.util.spec_from_file_location("gateway", DEPLOY / "model-gateway.py")
        gateway = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gateway)
    finally:
        del os.environ["GATEWAY_MODELS"]
    upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    gateway.UPSTREAM = f"http://127.0.0.1:{upstream.server_port}"
    gateway.Handler.log_message = lambda *args: None
    server = ThreadingHTTPServer(("127.0.0.1", 0), gateway.Handler)
    for target in (upstream, server):
        threading.Thread(target=target.serve_forever, daemon=True).start()

    def post(model):
        body = json.dumps({"model": model, "input": ["x"], "keep_alive": 0, "options": {"num_gpu": 99}}).encode()
        request = Request(f"http://127.0.0.1:{server.server_port}/api/embed", data=body, method="POST")
        try:
            return urlopen(request).status
        except HTTPError as error:
            return error.code

    try:
        assert post("gemma4:26b") == 403
        assert post("nomic-embed-text:latest") == 200
    finally:
        server.shutdown()
        upstream.shutdown()
    assert seen == [("/api/embed", {"model": "nomic-embed-text:latest", "input": ["x"], "options": {"num_gpu": 0}})]


def test_model_gateway_chat_filters_options_and_forces_num_ctx():
    import importlib.util
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.request import Request, urlopen

    seen = []

    class Upstream(BaseHTTPRequestHandler):
        def do_POST(self):
            seen.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    os.environ["GATEWAY_MODELS"] = "gemma4:26b"
    os.environ["GATEWAY_NUM_CTX"] = "16384"
    try:
        spec = importlib.util.spec_from_file_location("gateway", DEPLOY / "model-gateway.py")
        gateway = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gateway)
    finally:
        del os.environ["GATEWAY_MODELS"]
        del os.environ["GATEWAY_NUM_CTX"]
    upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
    gateway.UPSTREAM = f"http://127.0.0.1:{upstream.server_port}"
    gateway.Handler.log_message = lambda *args: None
    server = ThreadingHTTPServer(("127.0.0.1", 0), gateway.Handler)
    for target in (upstream, server):
        threading.Thread(target=target.serve_forever, daemon=True).start()

    body = json.dumps({
        "model": "gemma4:26b",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": True,
        "keep_alive": 0,
        "options": {
            "temperature": 0.2,
            "top_p": 0.9,
            "top_k": 40,
            "min_p": 0.05,
            "seed": 7,
            "num_predict": 128,
            "stop": ["\n"],
            "repeat_penalty": 1.1,
            "num_gpu": 0,
            "low_vram": True,
            "num_thread": 1,
            "num_ctx": 512,
        },
    }).encode()
    try:
        request = Request(f"http://127.0.0.1:{server.server_port}/api/chat", data=body, method="POST")
        assert urlopen(request).status == 200
    finally:
        server.shutdown()
        upstream.shutdown()

    assert len(seen) == 1
    path, forwarded = seen[0]
    assert path == "/api/chat"
    assert forwarded["keep_alive"] == -1
    assert forwarded["stream"] is False
    assert forwarded["options"] == {
        "temperature": 0.2,
        "top_p": 0.9,
        "top_k": 40,
        "min_p": 0.05,
        "seed": 7,
        "num_predict": 128,
        "stop": ["\n"],
        "repeat_penalty": 1.1,
        "num_ctx": 16384,
    }
