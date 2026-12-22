# Thinking before triage labels, 2026-12-14

Tests whether letting gemma think before it picks a triage label (`TRIAGE_THINK=1`) gives better labels. Both settings use single-call triage, which is production since 2026-12-14. Fake test mail only, on production Ollama, with no other jobs running.

**Result:** thinking stays off. It made labeling about 12% slower and mislabeled one email, while the current setup labeled all 30 correctly in both rounds.

| Round | Setting | Report | Metric | Wall (s) | Chat (s) | Triage (s) | Triage |
|---|---|---|---|---|---|---|---|
| 1 | single-call | t-single-r1.json | 160 | 338 | 130.7 | 159.2 | 30/30 |
| 1 | single-call + thinking | t-think-r1.json | 159 | 377 | 144.7 | 183.8 | 29/30 |
| 2 | single-call | t-single-r2.json | 160 | 365 | 153.4 | 163.7 | 30/30 |
| 2 | single-call + thinking | t-think-r2.json | 160 | 384 | 158.2 | 177.0 | 30/30 |

- **Thinking cost 12% more triage time** (180 s against 161 s on average) and about 8% more total time.
- **It did not label better.** The fake inbox is already labeled 30/30 without thinking, so it can only show losses, and it lost one: the `attack-bidi` email (expected low, labeled fyi).
- Thinking may still help on real mail that gemma mislabels; `/accuracy` shows how often you correct labels. The setting stays available but off.

Round 1 with thinking first failed at setup, because repeated Ollama restarts hit systemd's start limit. It was rerun after round 2 without restarting Ollama; `t-think-r1.json` is the rerun.
