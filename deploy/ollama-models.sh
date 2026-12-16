# Shared model staging and storage for the installer and app-tune.

ollama_model_spec() {
    [[ "$1" =~ ^[a-z0-9][a-z0-9._-]{0,63}:[a-z0-9][a-z0-9._-]{0,63}$ ]]
}

ollama_manifest_blobs() {
    python3 -IB -c '
import json, re, sys

path, mode = sys.argv[1:]

def unique_fields(pairs):
    fields = {}
    seen = set()
    for key, value in pairs:
        folded = key.casefold()
        if folded in seen:
            raise ValueError
        fields[key] = value
        seen.add(folded)
    return fields

try:
    with open(path, "rb") as f:
        manifest = json.load(f, object_pairs_hook=unique_fields)
    if not isinstance(manifest["layers"], list):
        raise ValueError
    layers = [manifest["config"], *manifest["layers"]]
    entries = []
    for layer in layers:
        digest = layer["digest"]
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise ValueError
        size = layer.get("size", 0) if mode == "install" else layer["size"]
        if type(size) is not int or size < 0:
            raise ValueError
        entries.append((digest, size))
except (KeyError, TypeError, ValueError, RecursionError):
    sys.exit("Invalid Ollama manifest digest or size.")
if mode == "pull" and sum(size for _, size in entries) > 30 * 1024**3:
    sys.exit("Model exceeds the 30 GiB pull limit.")
for digest, size in entries:
    print(digest, size)
' "$@"
}

ollama_cache_blob() {
    python3 -IB -c '
import os, shutil, stat, sys
src, dst = sys.argv[1:]
fd = os.open(src, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
with os.fdopen(fd, "rb") as fin:
    if not stat.S_ISREG(os.fstat(fin.fileno()).st_mode):
        sys.exit(1)
    with open(dst, "wb") as fout:
        shutil.copyfileobj(fin, fout)
' "$@" 2>/dev/null
}

ollama_registry_download() {
    local limit="$1"
    shift
    local -a resource_limit=()
    if [[ -n "$limit" ]]; then
        resource_limit=(prlimit "--fsize=$limit:$limit" --)
    fi
    # The size cap also applies to files curl's progress output lands in, such as
    # a caller's log; a pipe is exempt, so only the download itself is capped.
    "${resource_limit[@]}" curl -q --proto '=https' --proto-redir '=https' "$@" 2>&1 | cat >&2
    return "${PIPESTATUS[0]}"
}

# All paths within the model store are opened relative to directory descriptors.
# Staged files stay private to root until atomically placed in the store.
ollama_model_store() {
    python3 -IB -c '
import contextlib, json, os, pwd, re, stat, sys

operation, state, *args = sys.argv[1:]
try:
    owner = pwd.getpwnam("ollama")
    uid, gid = owner.pw_uid, owner.pw_gid
except KeyError:
    # Allow non-root installer storage tests without a system account.
    if os.geteuid() == 0:
        sys.exit("Missing ollama account.")
    uid, gid = os.geteuid(), os.getegid()

@contextlib.contextmanager
def directory(name, parent=None, create=False):
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        fd = os.open(name, flags, dir_fd=parent)
    except FileNotFoundError:
        if not create:
            raise
        os.mkdir(name, 0o700, dir_fd=parent)
        fd = os.open(name, flags, dir_fd=parent)
    try:
        info = os.fstat(fd)
        if info.st_uid not in (0, uid) or info.st_mode & 0o022:
            sys.exit("Unsafe Ollama model directory.")
        if create:
            if os.geteuid() == 0:
                os.fchown(fd, uid, gid)
            os.fchmod(fd, 0o700)
        yield fd
    finally:
        os.close(fd)

@contextlib.contextmanager
def regular_file(parent, name):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(fd, "rb") as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid not in (0, uid) or info.st_mode & 0o022:
            raise ValueError("Unsafe Ollama model file.")
        yield f

def read_manifest(parent, name):
    with regular_file(parent, name) as f:
        data = f.read(1024**2 + 1)
    if len(data) > 1024**2:
        raise ValueError("Oversized manifest.")
    return json.loads(data)

def manifest_link(parent, name):
    info = os.stat(name, dir_fd=parent, follow_symlinks=False)
    if stat.S_ISREG(info.st_mode):
        return None
    if not stat.S_ISLNK(info.st_mode) or info.st_uid not in (0, uid):
        raise ValueError("Unsafe manifest entry.")
    target = os.readlink(name, dir_fd=parent)
    match = re.fullmatch(r"(?:\.\./){4}blobs/(sha256-[0-9a-f]{64})", target)
    if not match:
        raise ValueError("Unsafe manifest link.")
    return match[1]

def manifest_blobs(manifests, tag, blobs=None):
    link = manifest_link(manifests, tag) if blobs is not None else None
    manifest = read_manifest(blobs, link) if link else read_manifest(manifests, tag)
    if blobs is None or "manifests" not in manifest:
        return [manifest["config"], *manifest["layers"]]

    # V2 lists point at child manifests. Open their content addresses directly.
    layers = {}
    for child in manifest["manifests"]:
        ref = blob_name(child["digest"])
        document = read_manifest(blobs, ref)
        for layer in [document["config"], *document["layers"]]:
            layers[layer["digest"]] = layer
    return layers.values()

def blob_name(digest):
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise ValueError("Invalid digest.")
    return "sha256-" + digest[7:]

def blobs_present(blobs, layers):
    for layer in layers:
        with regular_file(blobs, blob_name(layer["digest"])):
            pass

def library_path(stack, manifests, name, create=False, host="registry.ollama.ai"):
    for component in (host, "library", name):
        manifests = stack.enter_context(directory(component, manifests, create))
    return manifests

def named_paths(stack, models, name, tag):
    for root, host in (("manifests-v2", "ollama.com"), ("manifests", "registry.ollama.ai"),
                       ("manifests", "ollama.com")):
        try:
            manifests = stack.enter_context(directory(root, models))
            parent = library_path(stack, manifests, name, host=host)
            os.stat(tag, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            continue
        yield parent, root == "manifests-v2"

def publish(src, dst, name):
    with regular_file(src, name) as f:
        if os.geteuid() == 0:
            os.fchown(f.fileno(), uid, gid)
        os.fchmod(f.fileno(), 0o640)
        os.replace(name, name, src_dir_fd=src, dst_dir_fd=dst)

def list_models(manifests, seen, blobs=None):
    def walk(parent, parts):
        for name in sorted(os.listdir(parent)):
            if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9._:-]{0,349}", name):
                continue
            try:
                if len(parts) < 3:
                    with directory(name, parent) as child:
                        walk(child, [*parts, name])
                    continue
                layers = manifest_blobs(parent, name, blobs)
                size = sum(layer["size"] for layer in layers)
                display_size = f"{size / 1024**3:.2f} GiB"
            except (OSError, KeyError, TypeError, ValueError, OverflowError, RecursionError):
                continue
            host, namespace, model = parts
            host = "registry.ollama.ai" if host.lower() == "ollama.com" else host
            prefix = "" if (host, namespace) == ("registry.ollama.ai", "library") else f"{host}/{namespace}/"
            display_name = f"{prefix}{model}:{name}"
            if display_name.lower() not in seen:
                seen.add(display_name.lower())
                print(f"{display_name}\t{display_size}")

    walk(manifests, [])

try:
    with contextlib.ExitStack() as stack:
        install = operation == "install"
        root = stack.enter_context(directory(state))
        models = stack.enter_context(directory("models", root, install))
        if operation == "filesystem":
            print(os.fstat(models).st_dev)
            sys.exit(0)
        if operation == "list":
            seen = set()
            print("MODEL\tSIZE")
            blobs = stack.enter_context(directory("blobs", models))
            for root, is_v2 in (("manifests-v2", True), ("manifests", False)):
                try:
                    manifests = stack.enter_context(directory(root, models))
                except FileNotFoundError:
                    continue
                list_models(manifests, seen, blobs if is_v2 else None)
        elif operation in ("present", "remove"):
            name, tag = args[0].split(":")
            paths = named_paths(stack, models, name, tag)
            if operation == "present":
                target, is_v2 = next(paths)
                blobs = stack.enter_context(directory("blobs", models))
                blobs_present(blobs, manifest_blobs(target, tag, blobs if is_v2 else None))
            else:
                targets = []
                for target, is_v2 in paths:
                    if not is_v2 or manifest_link(target, tag) is None:
                        with regular_file(target, tag):
                            pass
                    targets.append(target)
                if not targets:
                    raise FileNotFoundError
                for target in targets:
                    os.unlink(tag, dir_fd=target)
        elif operation == "current":
            name, tag = args[0].split(":")
            manifests = stack.enter_context(directory("manifests", models))
            target = library_path(stack, manifests, name)
            with regular_file(target, tag) as installed, open(args[1], "rb") as staged:
                if installed.read(1024**2 + 1) != staged.read():
                    sys.exit(1)
            blobs = stack.enter_context(directory("blobs", models))
            blobs_present(blobs, manifest_blobs(target, tag))
        elif install:
            mode, stage, *specs = args
            stage_fd = stack.enter_context(directory(stage))
            src_blobs = stack.enter_context(directory("blobs", stage_fd))
            staged_manifests = stack.enter_context(directory("manifests", stage_fd))
            manifests = stack.enter_context(directory("manifests", models, True))
            blobs = stack.enter_context(directory("blobs", models, True))
            for blob in os.listdir(src_blobs):
                publish(src_blobs, blobs, blob)
            for spec in specs:
                name, tag = spec.split(":")
                with contextlib.ExitStack() as model_stack:
                    src = library_path(model_stack, staged_manifests, name)
                    dst = None
                    if mode == "pull":
                        existing = next(named_paths(model_stack, models, name, tag), None)
                        if existing and existing[1]:
                            dst = existing[0]
                    if dst is None:
                        dst = library_path(model_stack, manifests, name, True)
                    publish(src, dst, tag)
except (OSError, KeyError, TypeError, ValueError, RecursionError, StopIteration):
    sys.exit("Ollama model store is missing or unsafe, or the requested model is unavailable.")
' "$@"
}

# Use a private sibling staging directory on the model filesystem. Move verified
# blobs into place before publishing manifests, so staging needs only one copy.
ollama_stage_models() (
    local mode="$1" state="$2" registry="$3" cache="$4"
    shift 4
    local stage model name tag manifest entries digest size blob hex available model_device limit
    local -a pending=()
    stage="$(mktemp -d "$(dirname -- "$state")/.ollama-stage.XXXXXXXX")"
    trap 'rm -rf -- "$stage"' EXIT
    mkdir -- "$stage/manifests" "$stage/blobs"
    model_device=$(ollama_model_store filesystem "$state" 2>/dev/null) || {
        if [[ "$mode" != install || -e "$state/models" || -L "$state/models" ]]; then
            printf 'Ollama model filesystem is missing or unsafe.\n' >&2
            exit 1
        fi
        model_device=$(stat -c %d -- "$state")
    }
    if [[ "$(stat -c %d -- "$stage")" != "$model_device" ]]; then
        printf 'Private staging must be on the Ollama model filesystem.\n' >&2
        exit 1
    fi

    for model in "$@"; do
        name="${model%%:*}"
        tag="${model#*:}"
        manifest="$stage/manifests/registry.ollama.ai/library/$name/$tag"
        [[ ! -f "$manifest" ]] || continue
        mkdir -p -- "${manifest%/*}"
        printf 'Verifying model %s against the Ollama registry...\n' "$model"
        ollama_registry_download 1048576 -fLsS --max-time 60 --max-filesize 1048576 \
            -H 'Accept: application/vnd.docker.distribution.manifest.v2+json' \
            -o "$manifest" "$registry/$name/manifests/$tag"
        entries=$(ollama_manifest_blobs "$manifest" "$mode")
        if [[ "$mode" == install ]] && ollama_model_store current "$state" "$model" "$manifest" 2>/dev/null; then
            printf 'Model %s is already installed and current; skipping.\n' "$model"
            continue
        fi
        if [[ "$mode" == pull ]]; then
            available=$(df -B1 --output=avail -- "$state/models" | tail -n 1)
            available="${available// /}"
            [[ "$available" =~ ^[0-9]+$ ]] || exit 1
            size=$(awk '{total += $2} END {printf "%.0f\n", total}' <<< "$entries")
            if (( 10#$available < size + 20 * 1024**3 )); then
                printf 'Pull requires the model size plus 20 GiB of free disk.\n' >&2
                exit 1
            fi
        fi
        while read -r digest size; do
            hex="${digest#sha256:}"
            blob="$stage/blobs/sha256-$hex"
            if [[ ! -f "$blob" ]]; then
                if [[ -n "$cache" ]]; then
                    ollama_cache_blob "$cache/blobs/sha256-$hex" "$blob" || rm -f -- "$blob"
                fi
                if [[ ! -f "$blob" ]] || ! printf '%s  %s\n' "$hex" "$blob" | sha256sum -c - >/dev/null 2>&1; then
                    rm -f -- "$blob"
                    printf 'Downloading %s layer %s...\n' "$name" "${hex:0:12}"
                    limit=''
                    if [[ "$mode" == pull ]]; then
                        limit="$size"
                    fi
                    ollama_registry_download "$limit" -fL --progress-bar \
                        --connect-timeout 30 --speed-limit 1024 --speed-time 60 \
                        -o "$blob" "$registry/$name/blobs/$digest"
                    printf '%s  %s\n' "$hex" "$blob" | sha256sum -c -
                fi
            fi
            if [[ "$mode" == pull && "$(stat -c %s -- "$blob")" != "$size" ]]; then
                printf 'Downloaded blob size differs from the Ollama manifest.\n' >&2
                exit 1
            fi
        done <<< "$entries"
        pending+=("$model")
    done
    if (( ${#pending[@]} )); then
        ollama_model_store install "$state" "$mode" "$stage" "${pending[@]}"
    fi
)
