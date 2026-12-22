# Hausvogt

**A private, always-on personal agent that runs a 26B model on an 8 GB GPU and keeps its security out of the model's hands.**

Hausvogt reads your mail and calendars, triages your inbox, briefs you each morning, keeps your todos and notes, and drafts replies. You talk to it over Signal. Everything runs on your own machine: the model, the mail bridge, and the agent. No message, email or calendar entry goes to a cloud AI.

*A Vogt was the steward of a medieval household: he ran the lord's affairs and held the castle gate. A Hausvogt runs your house.*

## What it does

- **Inbox triage.** Every new email is labelled urgent, needs reply, FYI or low. Low mail is filed away, and a weekly list shows the low-priority senders you could unsubscribe from.
- **Briefs and check-ins.** A morning brief with today's events and assignments, a daily "top 3" prompt, and an evening wrap-up.
- **Chat over Signal.** Ask for an email, search your mail, add an event, or draft a reply in your own writing style. Anything that changes the outside world waits for your approval.
- **Todos and notes.** Urgent and longer-term todos, plus a Markdown notes vault with keyword and embedding search.
- **Feedback.** React 👍 or 👎, or send `/bad <note>`, and the note becomes a lesson in its prompt.

## Security does not depend on the model behaving

A local model reading untrusted email is a prompt-injection target. Hausvogt assumes the model can be talked into anything and enforces limits around it:

| Layer | What it stops |
|---|---|
| systemd sandbox per service (no home, read-only system, syscall filter, no new privileges) | A compromised agent reading other users' files or escalating |
| nftables rules per service user | Any process talking to Ollama, Bridge or Signal except the ones that should |
| Egress proxy with a host allowlist | The agent reaching any site except Signal, calendar feeds and named hosts |
| Untrusted wrapping of every email, feed and tool result | Third-party text being read as instructions |
| Staged actions with owner approval | Sends, moves, invites and writes happening without you |
| Outbound gating after untrusted reads | Data leaving through a web fetch or MCP tool after the agent has read mail |

The prompt-injection suite has 13 attacks; the production model resists all 13. Details are in [docs/SECURITY.md](docs/SECURITY.md).

## Runs on a 2017 GPU

Production runs `gemma4:26b` (Gemma 4 26B-A4B, Q4_K_M, with a draft model for speculative decoding) on a GTX 1070 Ti 8 GB with 31 GB RAM. Six models, several quants, flash attention, batching, an MoE expert cache and SSD offload were benchmarked against a fake-mail suite; each loser was rejected with data. Code changes cut the suite from 528 s to 382 s, and single-call triage cut triage time by another 23%.

![Model comparison](docs/perf/charts/1-model-comparison.png)

Full results and raw data: [docs/perf](docs/perf/README.md).

## Architecture

```
 Signal (you) ──▶ signal-cli daemon ──▶ ┌──────────────────────────┐
                                        │ Hausvogt                 │
 Proton Bridge (IMAP/SMTP) ◀──────────▶ │  agent · scheduler       │ ──▶ Ollama (gemma4:26b)
 Calendar ICS feeds ◀── egress proxy ◀─ │  connectors · transports │
 MCP servers (stdio) ◀────────────────▶ └──────────────────────────┘
                                          │
                                          ▼ notes vault (Markdown, optional Syncthing)
```

- **Connectors** are data sources: Proton Mail, ICS calendars, notes, Outlook, and any MCP server.
- **Transports** are chat channels. Signal is built in.
- Both are plugins. See [docs/EXTENDING.md](docs/EXTENDING.md) to write your own or to plug in an MCP server.

## Install

Hausvogt targets Ubuntu with systemd and an NVIDIA GPU with at least 8 GB.

```sh
git clone https://github.com/PelleKrab/hausvogt && cd hausvogt
sudo ./deploy/install.sh --driver --bridge --signal   # add --syncthing or --workspace if wanted
sudoedit /etc/hausvogt/hausvogt.env                   # mail, calendar and Signal settings
sudo bash deploy/signal-setup.sh                      # register the agent's Signal number
sudo systemctl start ollama hausvogt
```

Setup guides: [Signal](docs/SIGNAL.md), [calendars and Canvas](docs/CANVAS.md), [notes](docs/NOTES.md), [Outlook](docs/OUTLOOK.md), [models](docs/MODELS.md), [dashboard](docs/DASHBOARD.md).

Set `OWN_ADDRESSES` to a comma-separated list of additional addresses you send from. Hausvogt matches
them case-insensitively and includes `IMAP_USER` and `INVITE_SMTP_USER` automatically.
`IGNORE_OWN_EMAIL` defaults to on and hides matching mail from triage and briefs without moving it
or marking it read. Set it to `off` to keep only the existing `INVITE_SMTP_USER` filter.

## Development

```sh
uv sync
.venv/bin/python -m pytest -q tests deploy/tests   # unit, simulation and deploy tests
bash scripts/e2e.sh --tz America/Denver            # full run on the real model against fake mail
```

## License

MIT. See [LICENSE](LICENSE).
