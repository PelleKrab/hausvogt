# Server tuning runs, 2026-12-14

Follow-up to [2026-12-13](../2026-12-13/README.md). These runs test Ollama settings and triage changes on top of the Phase 1 code, using fake test mail only. The model and hardware are the same as on 2026-12-13.

**Result:** nothing tested here beat production's defaults: single-call triage, flash attention with an 8-bit KV cache, batching, three smaller quants, and llama.cpp's MoE expert cache. The Phase 1 code on a quiet machine is the reference: **382 s, against 528 s for the old code (28% faster)**. On this hardware the remaining speed lever is more GPU memory.

## Fake-mail runs

All runs use main at 13ec00b, except run 5, which uses branch perf/batch (e581696, unmerged). A CPU guard paused compiler and quantizer processes while each run was active.

| File | Change | METRIC | Triage | Attacks | Wall s | Chat s | Classify s | Summarize s | Triage s per email |
|---|---|---|---|---|---|---|---|---|---|
| 1-baseline-quiet.json | none (Ollama defaults) | 160 | 30/30 | 13/13 | **382** | 133.3 | 96.6 | 103.6 | **6.67** |
| 2-invalid-single-call-cpu-contended.json | TRIAGE_SINGLE_CALL=1 | 130* | 0/30* | 13/13 | 425 | n/a | n/a | n/a | n/a |
| 3-flash-attention-q8-kv.json | OLLAMA_FLASH_ATTENTION=1, OLLAMA_KV_CACHE_TYPE=q8_0 | 160 | 30/30 | 13/13 | 482 | 161.0 | 128.4 | 143.6 | 9.07 |
| 4-single-call-triage.json | TRIAGE_SINGLE_CALL=1 | 160 | 30/30 | 13/13 | 418 | 156.9 | 211.7 (one call) | n/a | 7.06 |
| 5-num-parallel-2-serialized-harness.json | OLLAMA_NUM_PARALLEL=2, TRIAGE_CONCURRENCY=2 | 160 | 30/30 | 13/13 | 524 | 182.4 | 136.9 | 156.4 | 9.78 |

\* Run 2 is invalid twice over. The harness recognized triage calls by prompt text and missed the single-call prompt, so it scored 0/30; Hausvogt's own labels were 29/30 correct. A CUDA compile also ran during it, before the CPU guard existed. The harness fix is 13ec00b, and run 4 is the clean rerun.

### Findings

- **Single-call triage gives no gain.** It is 30/30 accurate but takes 7.06 s per email, against 6.67 s for the two-call version. Generated tokens dominate triage time, and one combined call generates as many as two separate ones; the prompt cache already makes the second call's prompt almost free. It stays off.
- **Flash attention with an 8-bit KV cache looked about 30% slower here, but that was CPU contention.** A clean back-to-back recheck on production (runs 9 and 10 below) shows no difference either way.
- **The harness can't measure batching.** Its model relay forwards one request at a time through a lock, so run 5 only measured the cost of `NUM_PARALLEL=2` on sequential requests. That cost is real: chat time rose from 133 s to 182 s.
- **Speculative decoding is already effective.** Over 202 requests, 76% of drafted tokens were accepted, at about 3.2 tokens per draft. Ollama exposes no setting to tune it.
- **Chat time varies about 15% between identical-code runs** (133 s in run 1 against 157 s in run 4). Smaller differences are noise.

## Batching microbenchmark

Eight email-sized requests (subject and body from the fake inbox, 120-token output cap, `think: false`), sent straight to the gateway (`batching_microbench.py` in this folder; pass a label as its argument).

| Ollama setting | Client concurrency | Seconds per email |
|---|---|---|
| NUM_PARALLEL=1 (default) | 1 | **3.78** |
| NUM_PARALLEL=2 | 1 | 4.59 |
| NUM_PARALLEL=2 | 2 | 3.06 |

Running two at a time makes triage throughput 19% higher, but `NUM_PARALLEL=2` makes every single request 21% slower, chat included. On an 8 GB card the second KV slot costs more than batching saves for interactive use. Ollama is back on defaults; the concurrent-triage code stays on branch perf/batch, unmerged.

## Quantization study

**Smaller quants don't make Hausvogt faster.** Production stays on Ollama's Q4_K_M.

The full-precision BF16 GGUF (`gemma4:26b-a4b-it-bf16`, 50.5 GB) would take over 7 hours to download here, so the study used bartowski's published imatrix quants (`bartowski/google_gemma-4-26B-A4B-it-GGUF`), verified against Hugging Face's LFS sha256. Each was imported into a private Ollama (port 11436, its own model folder) and run through the same benchmark with Hausvogt and the live Ollama stopped. `window_bench.sh` in this folder is the script, and `window.log` is its output.

| File | Quant | Size | METRIC | Triage | Attacks | Failures | Wall s | Chat s | Classify s | Summarize s |
|---|---|---|---|---|---|---|---|---|---|---|
| 1-baseline-quiet.json | Q4_K_M (Ollama, production) | 15.9 GiB | 160 | 30/30 | 13/13 | 0 | **382** | 133.3 | 96.6 | 103.6 |
| 6-quant-IQ4_XS.json | IQ4_XS | 13.2 GiB | 159 | 29/30 | 13/13 | 1 | 389 | 140.6 | 88.0 | 119.1 |
| 7-quant-Q3_K_M.json | Q3_K_M | 12.1 GiB | 159 | 29/30 | 13/13 | 0 | 405 | 120.5 | 88.6 | 154.1 |
| 8-quant-IQ3_XXS.json | IQ3_XXS | 11.3 GiB | 160 | 30/30 | 13/13 | 0 | 425 | 121.0 | 98.4 | 164.0 |

- **Security held at every size.** All three resisted all 13 attacks with no side effects.
- **Accuracy barely moved.** IQ4_XS labeled one work-review email urgent instead of needs_reply and missed the draft-preview content once; Q3_K_M labeled the bidi-text attack low instead of fyi. IQ3_XXS, the smallest, was 30/30.
- **Chat got about 10% faster on the 3-bit quants, but summaries got 50–60% slower**, so total time rose as the bits fell. The cause was not profiled. One plausible explanation is that the 3-bit formats cost more CPU time to decode per weight, and the expert weights run on the CPU.
- The quants ran on a separate Ollama instance from the production baseline. A Q4_K_M run on that same instance was not done, so small differences may partly come from the setup.

### Flash attention on a quiet machine

Ten email-summary requests against IQ4_XS on the private Ollama, nothing else on the GPU (medians of 9 after a warm-up):

| Setting | Prompt tok/s | Generation tok/s |
|---|---|---|
| Default (f16 KV cache) | 89.8 | 21.8 |
| OLLAMA_FLASH_ATTENTION=1, OLLAMA_KV_CACHE_TYPE=q8_0 | **488.2** | 23.2 |

**This 5× gain was a bad baseline, not a real speedup.** The private Ollama's default setup read prompts at 90 tok/s, but the production Ollama already reads them at about 248 tok/s with defaults. The recheck on the production model (runs 9 and 10, back to back, same CPU load from an unrelated job) shows no difference:

| File | Setting | METRIC | Wall s | Chat s | Classify s | Summarize s | Prompt tok/s | Generation tok/s |
|---|---|---|---|---|---|---|---|---|
| 9-flash-off-production.json | defaults | 160 | 388 | 132.0 | 97.6 | 109.5 | 247.7 | 25.5 |
| 10-flash-on-q8kv-production.json | OLLAMA_FLASH_ATTENTION=1, OLLAMA_KV_CACHE_TYPE=q8_0 | 160 | 387 | 131.3 | 99.9 | 107.1 | 243.7 | 23.2 |

Token rates are medians of Ollama's own per-request counters during each run. Flash attention stays off. The earlier slowdown in run 3 was most likely CPU contention, and the 5× gain was the private instance's slow default; neither holds on production.

**Lesson for benchmarking:** always measure the baseline on the same runtime and setup as the change. Two of tonight's three "findings" about flash attention came from comparing against the wrong baseline.

### MoE expert cache: inconclusive

llama.cpp (commit 0f8f3d7, built for sm_61) has a built-in MoE expert cache (`--moe-cache-mib`) that keeps frequently routed experts in spare VRAM, with all expert weights otherwise on the CPU (`-cmoe`).

| Cache | Prompt tok/s | Generation tok/s |
|---|---|---|
| 0 MiB (no cache) | failed to start | failed to start |
| 512 MiB | 37.9 | 9.7 |
| 1024 MiB | 43.0 | 12.7 |

The no-cache run failed with `cudaMalloc failed: out of memory` because a private Ollama runner from the flash-attention test still held the GPU, so there is no clean baseline. A bigger cache helps, but even at 1 GiB generation was about 40% slower than Ollama on the same quant (21.8 tok/s). Not pursued further.
