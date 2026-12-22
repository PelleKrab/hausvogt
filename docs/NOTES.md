# Notes vault (Obsidian + Syncthing)

Hausvogt keeps long-term notes in an Obsidian vault: a folder of plain Markdown
files at `/var/lib/hausvogt-vault` on the server. Syncthing copies it to your
phone and laptop, end-to-end encrypted and peer to peer. No cloud service holds
the notes.

## What Hausvogt does with it

- Searches and reads notes to answer questions ("what did I say about the
  thesis?"). Search combines SQLite full-text keyword search with stemming (so
  "inverter" also finds "inverters") and local Ollama semantic embeddings.
- Writes dated lines to `Daily/YYYY-MM-DD.md`: your top 3, evening check-ins,
  `/note` text, and goals you share in chat.
- Saves notes you ask it to keep under `Hausvogt/`.
- Never edits your own notes outside `Daily/` and `Hausvogt/`, and only appends
  to daily notes.

## Signal commands

- `/notes` — lists the latest 15 notes by modified time, numbered with title
  and date.
- `/notes N` — shows numbered note `N` from the last `/notes` list or search in
  that chat (clipped to fit one Signal message if long).
- `/notes search terms` — searches notes and returns numbered matches, which
  you can open with `/notes N`.
- `/note text` — appends a timestamped line to today's `Daily/YYYY-MM-DD.md`.

## Semantic search (`EMBED_MODEL`)

Hausvogt sends note chunks to the Ollama server at `OLLAMA_URL` using
`EMBED_MODEL`, which defaults to `nomic-embed-text`. It caches the embeddings
in its local notes index and reuses them until a note changes.
Set `EMBED_MODEL=` in `/etc/hausvogt/hausvogt.env` (or `.env`) to use keyword
search only. Hausvogt also falls back to keyword search if Ollama or the
embedding model is unavailable.

Fresh installs with `deploy/install.sh` stage `nomic-embed-text:latest`
automatically. On an existing install, pull the model once.

```bash
sudo /usr/local/sbin/hausvogt-tune pull nomic-embed-text:latest
```

## Setup

1. Install Syncthing on the server:

   ```bash
   sudo bash /home/dev/agent/deploy/install.sh --syncthing
   ```

2. Install Syncthing on each device: **Syncthing-Fork** on Android, **Möbius
   Sync** on iPhone, or Syncthing from syncthing.net on a laptop.
3. Pair:

   ```bash
   sudo bash /home/dev/agent/deploy/syncthing-setup.sh
   ```

   It prints the server's device ID. Add it as a remote device on your phone or
   laptop, then paste that device's own ID into the script.
4. On the device, accept the **Hausvogt notes** folder and point it at an empty
   folder. In Obsidian, choose **Open folder as vault** on that folder.

To move existing Obsidian notes in, copy them into that synced folder on your
device. They sync to the server.

## Security

- Only the `hausvogt` and `syncthing` service users can open the vault, through
  ACLs. `dev` and the other services cannot.
- Text in notes is treated like email: reading a note marks the turn as
  untrusted, so a note can't make Hausvogt move mail, change memory, or write
  notes without an Approve tap.
- Synced symlinks are never followed. Hausvogt opens every path one folder at a
  time with no-follow flags and replaces files by rename.
- Syncthing's web API, which can change the vault, listens on loopback port 8384,
  and only the `syncthing` user and root can connect to it. Its keys in
  `/var/lib/syncthing` are hidden from every other service.
- Deleted or overwritten notes are kept in `.stversions` on the server.
