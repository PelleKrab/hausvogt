# Image mode

On the Hausvogt host, install a working NVIDIA driver, CUDA Toolkit 12.x with
Pascal `sm_61` support (12.9 recommended), CMake, and the toolkit's supported
C++ compiler and build tools. The installer looks for
`/usr/local/cuda-12.9/bin/nvcc` and then `nvcc` on its system PATH.

From the checkout, run `sudo bash deploy/install.sh --flux`. Signal must already
be set up for the owner. The same installer accepts `--signal` for a new Signal
setup. The opt-in builds [stable-diffusion.cpp](https://github.com/leejet/stable-diffusion.cpp/commit/25168e5e7ed004ebe3de90a877b0b1bd98217a91)
for CUDA and verifies each weight against a SHA-256 pinned in the installer.
The downloads total about 5.5 GB.

| Component | Exact file |
| --- | --- |
| FLUX.2 [klein] 4B, distilled, Apache 2.0 | [Unsloth `flux-2-klein-4b-Q4_K_M.gguf`](https://huggingface.co/unsloth/FLUX.2-klein-4B-GGUF/blob/main/flux-2-klein-4b-Q4_K_M.gguf) |
| Qwen3 4B text encoder | [Qwen `Qwen3-4B-Q4_K_M.gguf`](https://huggingface.co/Qwen/Qwen3-4B-GGUF/blob/main/Qwen3-4B-Q4_K_M.gguf) |
| FLUX.2 autoencoder | [Comfy-Org `flux2-vae.safetensors`](https://huggingface.co/Comfy-Org/Flux-2-Dev/blob/main/split_files/vae/flux2-vae.safetensors) |

- `sudo hausvogt-image on` unloads Gemma and stops Ollama, then starts FLUX.
- `sudo hausvogt-image status` shows the active mode.
- `sudo hausvogt-image off` stops FLUX, starts Ollama, and reloads Gemma.
- On legacy installs, use `sudo sidekick-image on|off|status`.

While image mode is active, send a text prompt to Hausvogt in your owner Signal
chat. Hausvogt acknowledges the prompt and sends a 512 × 512 PNG. Commands and
pending approvals continue to work. Scheduled features that need Gemma are
unavailable while Ollama is stopped. Image mode starts off after a reboot.

The GTX 1070 Ti configuration uses CPU text encoding, CUDA denoising and tiled
VAE decode, and keeps the Q4 denoiser weights resident in VRAM. A direct server
benchmark at 512 × 512 with four Euler steps measured 36.25 s for the first image
and a warm median of 8.61 s, down from 155.69 s with the stock settings. Peak
VRAM was 3,647 MiB. For the benchmark prompt, the warm image differed from the
stock image by at most one RGB level per channel.
