# Signal (end-to-end encrypted chat)

Hausvogt talks to you over Signal. Signal messages are end-to-end encrypted, so
Signal's servers cannot read your briefs, email summaries, or calendar. (Hausvogt
used Telegram before; Telegram bot chats are not end-to-end encrypted, so it was
removed.)

Signal has no inline buttons, so everything is a text reply:

- Staged actions: `approve 1` or `decline 1`. A bare `yes` or `no` works when only
  one action is waiting.
- Urgent email: quote the message and reply `archive`, `reply`, or `ignore`. Or
  act on an email from the last `/inbox` by number: `archive 2`, `reply 2`,
  `ignore 2`, `low 2`.
- Evening check-in: `done 1 3, tomorrow 2` (`later` moves one to Longer term).
- Top 3: quote the morning question with your picks, or send `/top3 a, b, c`.
- Unsubscribe list: `/unsubscribe draft` and `/unsubscribe low`.

## How it runs

- `signal-cli` runs as its own sandboxed `signal` system user and exposes a
  JSON-RPC daemon on `127.0.0.1:19500`, reachable only by `hausvogt` and `root`.
- The bot has its **own** Signal number (a spare number you register once). You
  message that number from your **personal** Signal.
- `SIGNAL_ACCOUNT` is the bot's number; `SIGNAL_OWNER` is your personal number, your Signal ID,
  or both separated by a comma. Only messages from `SIGNAL_OWNER` are answered. If you hide your
  number in Signal, the bot sees only your ID: send it a message, and Hausvogt's log shows the ID it
  ignored ("Ignoring Signal message from a non-owner sender ...").
- Account data lives in `/var/lib/signal` (`0700`), unreadable by `dev`.

## One-time setup

1. Get a spare number for the bot (a free Google Voice number works, or a cheap
   prepaid SIM). It only needs to receive one SMS or voice call.

2. Install signal-cli and the daemon (installs a JRE):

   ```bash
   sudo bash /home/dev/agent/deploy/install.sh --signal
   ```

   The installer pins a signal-cli version and refuses a download whose sha256
   doesn't match. Signal rejects old clients with error 499
   (DeprecatedVersionException); to move to a newer release, set
   `SIGNAL_CLI_VERSION` and `SIGNAL_CLI_SHA256` after checking its GPG signature.

3. Register the bot number and set a registration-lock PIN:

   ```bash
   sudo bash /home/dev/agent/deploy/signal-setup.sh
   ```

   It asks for a captcha token (solve one at https://signalcaptchas.org/registration/generate.html), the
   SMS/voice code, and a PIN. **Keep the PIN.** It is required to re-register the
   number later and blocks anyone who is later assigned the number from taking
   over the bot's Signal account.

4. Put the numbers in `/etc/hausvogt/hausvogt.env` with `sudoedit`:

   ```text
   SIGNAL_ACCOUNT=+1BOTNUMBER
   SIGNAL_OWNER=+1YOURNUMBER
   ```

   Set `SIGNAL_ACCOUNT` to the same number in `/etc/hausvogt/signal.env`.

5. Start the services:

   ```bash
   sudo systemctl start signal.service hausvogt.service
   ```

   Message the bot from your personal Signal and send `/help`.

## Weekly keepalive

The Signal transport texts you a short liveness message once a week, so you
notice if the link ever goes quiet. The timestamp is stored in
`/var/lib/signal/signal-keepalive.json`; a fresh install stays silent for the
first week.

**This does not keep a Google Voice number from being reclaimed.** Google Voice
counts carrier SMS and calls, not Signal traffic, and reclaims idle numbers
after a few months. To keep a Voice number, use the Voice app itself now and
then, or use a prepaid SIM you keep active. If the bot's number is lost, the
registration-lock PIN still prevents a new holder from taking over the account.
