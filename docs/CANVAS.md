# Canvas (assignments and course calendar)

Canvas has no API access for you, but it does not need one. Canvas publishes a
personal **Calendar Feed** (an ICS link) that lists your assignment due dates and
course events. Hausvogt reads it through the same calendar connector as your
Proton and Outlook calendars, so Canvas work shows up in `/today`, the morning
brief, the evening wrap (including a **Due in the next 3 days** section for
upcoming assignments), and the 15-minute reminders. No login on the server.

## Setup

1. In Canvas on the web, open **Calendar** (left nav). At the bottom-right of the
   calendar, click **Calendar Feed**. Copy the URL. It looks like
   `https://yourschool.instructure.com/feeds/calendars/user_XXXXXXXX.ics` (some
   schools show it as `webcal://…`; Hausvogt converts `webcal://` to `https://`).

2. With `sudoedit /etc/hausvogt/hausvogt.env`, add the link to
   `CALENDAR_ICS_URLS`, comma-separated with your other calendars, on one line:

   ```text
   CALENDAR_ICS_URLS=https://calendar.proton.me/...,https://yourschool.instructure.com/feeds/calendars/user_XXXX.ics
   ```

3. With `sudoedit /etc/hausvogt/egress.env`, add the Canvas host so the sandbox
   lets Hausvogt reach it (just the host, no path):

   ```text
   EGRESS_EXTRA_HOSTS=yourschool.instructure.com
   ```

   If you already listed other hosts (such as `outlook.office365.com`), keep them
   and add this one with a comma.

4. Apply it:

   ```bash
   sudo systemctl restart egress-proxy hausvogt
   ```

   Then send `/today` to the bot. Assignment due dates appear as all-day or timed
   events. If a feed fails to load, the log names the host:
   `sudo journalctl --namespace=hausvogt -n 30 --no-pager | grep -i calendar`.

## Notes

- The feed is **read-only**: Hausvogt can show and remind you about Canvas due
  dates, but cannot submit work or change anything in Canvas.
- Treat the feed URL like a password; anyone with it can read your Canvas
  calendar. If it leaks, reset it in Canvas (the feed URL rotates when you reset
  your approved integrations).
- Canvas refreshes the feed periodically, and Hausvogt re-fetches it in the
  background, so a newly posted assignment shows up within a few hours, not
  instantly.
