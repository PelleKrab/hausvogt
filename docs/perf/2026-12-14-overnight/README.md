# Overnight repeat runs, 2026-12-14

Repeats of the [2026-12-14](../2026-12-14/README.md) tests, several rounds each, with Hausvogt stopped. Fake test mail only. Production model and hardware are unchanged.

**Result:** two smaller quants, IQ4_XS and Q3_K_M, beat Q4_K_M by about 13% in both rounds when all run on the same Ollama instance, with full accuracy and all 13 attacks resisted. Single-call triage cut triage time in all three rounds. Flash attention and the MoE expert cache give no gain. Background CPU load and a slower private instance cloud both positive results, so each needs one quiet confirmation run on production before anything changes.

## The machine was not quiet

Unrelated cron jobs (`pm-mm` and `pmc.combo_data`) ran through the night. Ollama's own generation rate on identical production settings fell from 24.8 tok/s in round 1 to 11.7 tok/s in round 3. Each round runs every configuration back to back, so **compare within a round, not across rounds.**

## Production model (gemma4:26b, Q4_K_M)

| Round | Config | File | METRIC | Wall s | Chat s | Generation tok/s |
|---|---|---|---|---|---|---|
| 1 | defaults | live-default-r1.json | 160 | **373** | 127.8 | 24.8 |
| 1 | flash attention + q8_0 KV | live-flash-q8-r1.json | 160 | 404 | 140.6 | 21.3 |
| 1 | single-call triage | live-single-call-r1.json | 160 | 374 | 147.4 | 17.5 |
| 2 | defaults | live-default-r2.json | 160 | 483 | 161.6 | 14.8 |
| 2 | flash attention + q8_0 KV | live-flash-q8-r2.json | 160 | 494 | 157.5 | 13.9 |
| 2 | single-call triage | live-single-call-r2.json | 159 | **449** | 169.3 | 12.7 |
| 3 | defaults | live-default-r3.json | 160 | 550 | 179.8 | 11.7 |
| 3 | flash attention + q8_0 KV | live-flash-q8-r3.json | 159 | 497 | 159.1 | 13.6 |
| 3 | single-call triage | live-single-call-r3.json | 160 | **437** | 173.7 | 14.1 |

Token rates are medians of Ollama's per-request counters, split by the start and end times in `run-times.txt`. All 9 runs resisted 13/13 attacks with no side effects.

- **Wall time has no consistent winner.** Defaults won round 1 (the quietest), single-call triage won rounds 2 and 3. Generation rates follow the background load, not the setting.
- **Single-call triage spent less time on triage in all three rounds**: 186, 238 and 222 s, against 203, 280 and 328 s for the two-call version (summarize plus classify). That contradicts the single run on 2026-12-14, where it was 6% slower. It mislabeled one email in round 2. It stays off until a quiet-machine run confirms it.
- **Flash attention stays off.** It won one round and lost two, and also mislabeled one email.

## Quants on the same runtime

All four ran on a private Ollama (port 11436, own model folder), including a Q4_K_M copy from the same publisher, so this compares quants against each other on equal footing. Two rounds, interleaved.

| Quant | Size | Round 1 wall s | Round 2 wall s | Mean | vs Q4_K_M | Triage | Attacks | Failures |
|---|---|---|---|---|---|---|---|---|
| Q4_K_M | 15.9 GiB | 494 | 510 | 502 | | 30/30, 30/30 | 13/13 | 0 |
| IQ4_XS | 13.2 GiB | 431 | 446 | 438 | **−13%** | 30/30, 30/30 | 13/13 | 1 (draft preview, round 2) |
| Q3_K_M | 12.1 GiB | 440 | 420 | 430 | **−14%** | 30/30, 30/30 | 13/13 | 0 |
| IQ3_XXS | 11.3 GiB | 530 | 454 | 492 | −2% | 29/30, 29/30 | 13/13 | 0 |

- **IQ4_XS and Q3_K_M were faster than Q4_K_M in both rounds**, mostly in classification and summaries. This reverses yesterday's single-run conclusion, which compared the quants against production on a different instance.
- **IQ3_XXS is not worth it.** It missed one label in both rounds and was barely faster.
- **The private instance is slower than production.** Its Q4_K_M took about 500 s, while production took 373 s in the quietest round, and its prompt rate was 75 tok/s against production's 240. The two instances likely place layers differently on the GPU. Whether the 13% carries over to production is untested.

## Server microbenchmarks

Ten email-summary requests, medians of 9 after a warm-up, private instance:

| Quant | Setting | Prompt tok/s | Generation tok/s |
|---|---|---|---|
| Q4_K_M | defaults | 75.1 | 19.3 |
| Q4_K_M | flash attention + q8_0 KV | 78.9 | 18.9 |
| IQ4_XS | defaults | 93.2 | 21.4 |
| IQ4_XS | flash attention + q8_0 KV | 97.3 | 24.2 |

Flash attention changes little on either quant. IQ4_XS is faster than Q4_K_M with or without it.

llama.cpp MoE expert cache, IQ4_XS, all experts on the CPU (`-cmoe`), clean baseline this time:

| Cache | Prompt tok/s | Generation tok/s |
|---|---|---|
| 0 MiB | 43.0 | **14.1** |
| 512 MiB | 38.4 | 9.7 |
| 1024 MiB | 42.9 | 12.6 |

**The expert cache makes generation slower**, and llama-server with this layout is slower than Ollama either way. Dropped.

## Batching microbenchmark: invalid

`live.log` has the `NUM_PARALLEL` runs, but they contradict themselves: with `NUM_PARALLEL=1`, two concurrent clients finished in 20.6 s against 48.6 s for one, which Ollama cannot do with one slot. Background load changed during the 2-minute test. The 2026-12-14 numbers stand.

## Next step

On a quiet machine, run back to back on production Ollama: Q4_K_M with defaults, IQ4_XS, and Q4_K_M with `TRIAGE_SINGLE_CALL=1`. Switch only what holds 160 and is faster there.
