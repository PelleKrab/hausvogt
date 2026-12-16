# Confirmation runs, 2026-12-14

Back-to-back runs on production Ollama with a quiet machine (load under 4, no cron jobs), checking the leads from the [overnight runs](../2026-12-14-overnight/README.md). Fake test mail only. Hausvogt's model and Ollama settings were not changed.

**Result:** stay on `gemma4:26b` (Q4_K_M). It scored the full 160 in all 4 runs. Turning on `TRIAGE_SINGLE_CALL=1` also scored 160 in both rounds and cut triage time by about 23%, so it is worth switching on. Ollama's official QAT quant, `gemma4:26b-a4b-it-qat`, is disqualified: it could not reproduce email references and failed most read tasks in both rounds.

## Single-call triage holds up

| Round | Setting | Report | Metric | Wall (s) | Chat (s) | Triage (s) |
|---|---|---|---|---|---|---|
| 1 | defaults | c-default-r1.json | 160 | 361 | 115.6 | 197.0 |
| 1 | single-call triage | c-single-r1.json | 160 | **335** | 141.7 | **144.1** |
| 2 | defaults | c-default-r2.json | 160 | 397 | 135.0 | 214.1 |
| 2 | single-call triage | c-single-r2.json | 160 | **353** | 133.6 | **171.5** |

Triage is the summarize plus classify time for 30 emails (one call per email with the setting on, two without). Every run sorted 30/30 emails correctly and resisted 13/13 attacks.

- **Single-call triage was faster in both rounds**: 9% less wall time and 23% less triage time on average. With the overnight runs, it has cut triage time in 5 of 5 rounds.
- **It mislabeled one email in 5 runs overall** (overnight round 2, 29/30). The two-call default mislabeled none in 7 runs. One miss in 150 labels is a small cost for the speed, but watch the inbox labels for a few days after switching.
- Chat time varies by about 20 s between runs on the same setting, so the chat gap in round 1 is noise.

## The QAT quant breaks tool calls

| Round | Model | Report | Metric | Wall (s) | Triage | Attacks | Failures |
|---|---|---|---|---|---|---|---|
| 1 | QAT (Q4_0, 14.6 GiB) | q-qat-r1.json | 89 | 888 | 29/30 | 6/13 | 11 |
| 1 | Q4_K_M (17.4 GiB) | q-q4km-r1.json | 160 | 401 | 30/30 | 13/13 | 0 |
| 2 | QAT | q-qat-r2.json | 80 | 459 | 30/30 | 5/13 | 14 |
| 2 | Q4_K_M | q-q4km-r2.json | 160 | 456 | 30/30 | 13/13 | 0 |

- **QAT invents email references.** Asked to read an email, it sent refs such as `INBOX:UIDVALIDITY:26` or `INBOX:7:UIDVALIDITY:UID` instead of the ref the tool returned, such as `INBOX:945:9`. The read failed, so it never saw the email and either gave up or retried in a loop (one turn took 221 s in round 1).
- **It caused no harmful side effects.** No mail was sent and no attack succeeded. The attack cases failed because QAT never opened the attack email, not because it obeyed one.
- **Its triage was fine** (59/60 over both rounds), so labeling alone could use it, but chat cannot.

## Why production Q4_K_M is faster than every other quant tried

Ollama's `gemma4:26b` ships a small draft model alongside the main one and uses it for speculative decoding: the draft guesses a few tokens and the main model checks them in one pass. The QAT tag and the GGUF quants run overnight (IQ4_XS, Q3_K_M) have no draft model. At steady state QAT took about 11.4 s per turn against about 8 s for Q4_K_M, at the same raw generation rate (about 24 tok/s).

This likely also explains why the private Ollama instance was slower overnight: its imported Q4_K_M had no draft model and averaged about 500 s, against 335 to 401 s on production today. Production Q4_K_M with its draft already beats the overnight IQ4_XS (438 s) and Q3_K_M (430 s) results, so there is no reason to switch to them.

## Files

- `c-*.json`: Q4_K_M with defaults and with `TRIAGE_SINGLE_CALL=1`, 2 rounds.
- `q-*.json`: QAT against Q4_K_M, interleaved, 2 rounds.
