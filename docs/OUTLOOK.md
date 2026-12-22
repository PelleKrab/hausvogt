# Microsoft 365 (Outlook) setup

Hausvogt can connect to a school or work Microsoft 365 account via Microsoft Graph using the OAuth device-code flow. It reads mail and calendar and saves drafts without ever requesting permission to send mail.

## Recommended when your school blocks connectors

If your school blocks app consent (the **Need admin approval** screen), the OAuth
connector below will not work, and there is **no "Outlook bridge" to run on the
server**: Microsoft disabled password-based IMAP/SMTP (basic auth) for Microsoft
365, and locked-down education tenants require the same OAuth that is blocked. The
reliable path reuses machinery Hausvogt already has, and needs no new code:

- **Mail → forward to Proton.** In Outlook on the web: **Settings → Mail → Rules
  → Add new rule**, condition **Apply to all messages**, action **Forward to**
  (or **Redirect to**) your Proton address. Hausvogt already reads Proton, so
  your school mail flows in and is triaged like the rest. Replies drafted to a
  forwarded message come from your Proton address; send school replies from
  Outlook yourself.
- **Calendar → publish an ICS link.** In Outlook on the web: **Settings →
  Calendar → Shared calendars → Publish a calendar**, pick your calendar and a
  detail level, **Publish**, and copy the **ICS** link. Add it to
  `CALENDAR_ICS_URLS` in `/etc/hausvogt/hausvogt.env` (comma-separated with your
  Proton links), and add `outlook.office365.com` to `EGRESS_EXTRA_HOSTS` in
  `/etc/hausvogt/egress.env`. Then `sudo systemctl restart egress-proxy hausvogt`.

This gives Hausvogt your school mail and calendar without handing any cloud
machine your school login. The OAuth connector below is built and parked; use it
only if your IT grants admin consent.

## 1. Register an app at entra.microsoft.com

1. Sign in to [entra.microsoft.com](https://entra.microsoft.com) (using a personal Microsoft account or your school tenant if allowed).
2. Go to **Identity > Applications > App registrations > New registration**.
   - **Name**: e.g. `Hausvogt`
   - **Supported account types**: **Accounts in any organizational directory (Any Microsoft Entra ID tenant - Multitenant)** for `OUTLOOK_TENANT=organizations` (or **Single tenant** if you set `OUTLOOK_TENANT` to your school's tenant ID).
   - **Redirect URI**: select **Public client/native (mobile & desktop)** and enter `https://login.microsoftonline.com/common/oauth2/nativeclient`.
3. Under **Authentication > Advanced settings**, set **Allow public client flows** to **Yes** and save.
4. Under **API permissions > Add a permission > Microsoft Graph > Delegated permissions**, add **only** these 4 permissions:
   - `User.Read`
   - `Mail.ReadWrite` (needed to save drafts; Hausvogt never requests `Mail.Send`)
   - `Calendars.Read`
   - `offline_access`
5. Copy the **Application (client) ID** from the **Overview** page.

## 2. Configure and sign in

Add the client ID to your `.env` (or `/etc/hausvogt/hausvogt.env`):

```sh
OUTLOOK_CLIENT_ID=<your-client-id>
OUTLOOK_TENANT=organizations
```

Run the one-time device login as the `hausvogt` user (or in your local environment):

```sh
hausvogt outlook-login
```

Open the printed URL, enter the code, and sign in with your `.edu` account. Hausvogt stores the MSAL token cache (including the refresh token) in `DATA_DIR/outlook_token.json` with mode `0600` and refreshes tokens silently afterwards.

## 3. If your school blocks consent ("Need admin approval")

Many university tenants block unverified user consent for `Mail.ReadWrite` or `Calendars.Read`. If you see a **Need admin approval** screen:

- Ask your school IT helpdesk to grant admin consent for your app registration, **or** use these no-admin fallbacks:
  - **Calendar fallback**: In Outlook on the web, go to **Settings > Calendar > Shared calendars > Publish a calendar**, choose your calendar, publish an **ICS** link, and add it to `CALENDAR_ICS_URLS` in `/etc/hausvogt/hausvogt.env`, and add `outlook.office365.com` to `EGRESS_EXTRA_HOSTS` in `/etc/hausvogt/egress.env`.
  - **Mail fallback**: In Outlook on the web, go to **Settings > Mail > Rules** and add a rule that redirects or forwards incoming mail to your Proton Mail address.
