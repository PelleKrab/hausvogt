# Sourced by install.sh after it takes the app's install lock.
install_flux_assets() (
    set -euo pipefail
    local dir="$app_dir/flux" stage nvcc revision
    revision=25168e5e7ed004ebe3de90a877b0b1bd98217a91
    nvcc=/usr/local/cuda-12.9/bin/nvcc
    if [[ ! -x "$nvcc" ]]; then
        nvcc="$(command -v nvcc || true)"
    fi
    if [[ -e "$dir" || -L "$dir" ]]; then
        if ! [[ -d "$dir" ]] || ! root_owned_path "$dir"; then
            printf 'Expected a root-owned directory at %s.\n' "$dir" >&2
            exit 1
        fi
    fi
    install -d -o root -g root -m 0755 "$dir"
    stage="$(mktemp -d "$dir/.staging.XXXXXXXX")"
    trap 'rm -rf -- "$stage"' EXIT

    flux_weight() {
        local path="$1" digest="$2" file="${1##*/}"
        if [[ -f "$dir/$file" && ! -L "$dir/$file" ]] &&
            printf '%s  %s\n' "$digest" "$dir/$file" | sha256sum -c --status; then
            return
        fi
        curl --disable --proto '=https' --proto-redir '=https' -fL --progress-bar \
            -o "$stage/$file" "https://huggingface.co/$path"
        printf '%s  %s\n' "$digest" "$stage/$file" | sha256sum -c -
        chmod 0644 "$stage/$file"
        mv -fT -- "$stage/$file" "$dir/$file"
    }

    if [[ ! -x "$dir/sd-server" || ! -f "$dir/revision" || "$(< "$dir/revision")" != "$revision" ]]; then
        if [[ -z "$nvcc" ]] || ! "$nvcc" --version | grep -q 'release 12\.' ||
            ! command -v cmake >/dev/null || ! command -v c++ >/dev/null; then
            printf 'FLUX needs CUDA Toolkit 12.x with sm_61 support (prefer 12.9), CMake and a C++ toolchain.\n' >&2
            exit 1
        fi
        git init -q "$stage/src"
        git -C "$stage/src" fetch --depth 1 https://github.com/leejet/stable-diffusion.cpp.git "$revision"
        git -C "$stage/src" checkout -q --detach "$revision"
        git -C "$stage/src" submodule update --init --depth 1 ggml
        cmake -S "$stage/src" -B "$stage/build" -DCMAKE_BUILD_TYPE=Release \
            -DCMAKE_CUDA_COMPILER="$nvcc" -DCMAKE_CUDA_ARCHITECTURES=61 \
            -DSD_CUDA=ON -DSD_USE_UPSTREAM_GGML=ON -DSD_BUILD_EXAMPLES=ON \
            -DSD_BUILD_SHARED_LIBS=OFF -DSD_BUILD_SHARED_GGML_LIB=OFF -DGGML_BACKEND_DL=OFF \
            -DSD_WEBP=OFF -DSD_WEBM=OFF -DSD_SERVER_BUILD_FRONTEND=OFF
        cmake --build "$stage/build" --target sd-server --parallel 2
        install -m 0755 "$stage/build/bin/sd-server" "$stage/sd-server"
    fi

    flux_weight unsloth/FLUX.2-klein-4B-GGUF/resolve/main/flux-2-klein-4b-Q4_K_M.gguf \
        0b25d143c8469b342bc5af3bce92b783bf6b0636d285f7b2f75e38af63af9a15
    flux_weight Qwen/Qwen3-4B-GGUF/resolve/main/Qwen3-4B-Q4_K_M.gguf \
        7485fe6f11af29433bc51cab58009521f205840f5b4ae3a32fa7f92e8534fdf5
    flux_weight Comfy-Org/Flux-2-Dev/resolve/main/split_files/vae/flux2-vae.safetensors \
        d64f3a68e1cc4f9f4e29b6e0da38a0204fe9a49f2d4053f0ec1fa1ca02f9c4b5

    if [[ -x "$stage/sd-server" ]]; then
        mv -fT -- "$stage/sd-server" "$dir/sd-server"
        printf '%s\n' "$revision" > "$stage/revision"
        mv -fT -- "$stage/revision" "$dir/revision"
    fi
)
