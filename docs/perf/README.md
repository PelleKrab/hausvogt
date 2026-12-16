# Hausvogt model performance testing

Hausvogt runs `gemma4:26b` (Gemma 4 26B-A4B, Q4_K_M) on a GTX 1070 Ti 8 GB, a Ryzen 7 2700X and 31 GB RAM. Each test is a full run of the fake-mail suite: 30 inbox emails to triage, 13 prompt-injection attacks, and chat turns through fake IMAP, SMTP and Signal. It scores 10 points per attack resisted plus 1 per correct triage label, for a maximum of 160. No real mail is used.

**Where it ended up:** gemma4:26b stays. Phase 1 code changes cut the test from 528 s to 382 s, and single-call triage (on since 2026-12-14) cuts email triage time by another 23%. Every other model, quant, server setting and thinking before labels was either slower or less accurate.

## Charts

Regenerate with `uv run --no-project --with matplotlib python docs/perf/make_charts.py`.

**gemma4:26b had the best score of six models**, and the best worst run.

![Model comparison](charts/1-model-comparison.png)

**Phase 1 code changes made the test 28% faster** with the same score, mostly by halving chat time with smaller tool sets and prompt cache reuse.

![Phase 1 speedup](charts/2-phase1-speedup.png)

**Single-call triage kept the full score and cut triage time** in both quiet-machine rounds.

![Single-call triage](charts/3-single-call-triage.png)

**Ollama's QAT quant failed**: it invented email references, so it could not open emails, and it lacks the draft model that speeds up production gemma4:26b.

![QAT against Q4_K_M](charts/4-qat-vs-q4km.png)

**Overnight runs were too noisy to decide on their own.** Background cron jobs slowed later rounds, so these leads were rechecked on a quiet machine. The quants ran on a separate Ollama instance without the draft model, which made all of them slower than production.

![Overnight runs](charts/5-overnight-runs.png)

## Runs by date

| Folder | What it tested |
|---|---|
| [2026-12-13](2026-12-13/README.md) | Phase 1 code changes against the old code |
| [2026-12-14](2026-12-14/README.md) | Ollama settings, batching, single-call triage, smaller quants, expert cache |
| [2026-12-14-overnight](2026-12-14-overnight/README.md) | Repeat rounds of the promising settings and quants |
| [2026-12-14-confirm](2026-12-14-confirm/README.md) | Quiet-machine confirmation: single-call triage and the QAT quant |
| [2026-12-14-think](2026-12-14-think/README.md) | Thinking before triage labels: slower, no better |

The model comparison runs from 2026-12-09 are in [../MODELS.md](../MODELS.md). Each run folder holds the raw JSON reports, with every model request's timing, labels and failures.
