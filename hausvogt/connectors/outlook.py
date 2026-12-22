"""Microsoft 365 (Outlook) connector via Microsoft Graph and MSAL device-code auth."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Callable
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone, tzinfo
from email.utils import getaddresses
from pathlib import Path
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx
import msal

from .base import (
    Connector,
    Item,
    Tool,
    format_email_address,
    load_fired_ids,
    save_fired_ids,
    tool_schema,
    write_private_atomic,
)
from .email import clean_body, compact_mail_results, trim_reply

_UTC = timezone.utc
log = logging.getLogger(__name__)
_GRAPH_BASE = "https://graph.microsoft.com/v1.0"
_LOGIN_BASE = "https://login.microsoftonline.com"
_TENANT_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_MESSAGE_SELECT = "id,subject,from,toRecipients,receivedDateTime,internetMessageId,body,bodyPreview,isRead"
_MAIL_HEADERS_SELECT = "id,subject,from,receivedDateTime"
_EVENT_SELECT = "id,subject,body,bodyPreview,start,end,location,isAllDay,isCancelled"
_EVENT_AGENDA_SELECT = "id,subject,start,end,location,isAllDay,isCancelled"

# MSAL automatically adds reserved scopes (offline_access, openid, profile) and
# raises ValueError if they are passed explicitly. Never add Mail.Send or *.ReadWrite.All / Directory*.
SCOPES: tuple[str, ...] = ("User.Read", "Mail.ReadWrite", "Calendars.Read")
EFFECTIVE_SCOPES: tuple[str, ...] = (*SCOPES, "offline_access")


def _authority(tenant: str) -> str:
    value = (tenant or "organizations").strip()
    if not _TENANT_RE.match(value):
        raise ValueError("Invalid OUTLOOK_TENANT value")
    return f"{_LOGIN_BASE}/{value}"


def _load_cache(path: Path) -> msal.SerializableTokenCache:
    cache = msal.SerializableTokenCache()
    if path.is_file():
        cache.deserialize(path.read_text(encoding="utf-8"))
    return cache


def _save_cache(path: Path, cache: msal.SerializableTokenCache) -> None:
    write_private_atomic(path, cache.serialize().encode("utf-8"))


def outlook_login(settings: Any, *, app_factory: Any = msal.PublicClientApplication) -> None:
    """Run MSAL device-code flow once and persist the token cache with mode 0600."""
    if not settings.outlook_client_id:
        raise ValueError("OUTLOOK_CLIENT_ID is required")
    try:
        cache = _load_cache(settings.outlook_token_path)
    except (OSError, ValueError):
        log.warning("Existing Outlook token cache could not be read; starting with a fresh cache")
        cache = msal.SerializableTokenCache()
    app = app_factory(
        settings.outlook_client_id,
        authority=_authority(settings.outlook_tenant),
        token_cache=cache,
    )
    flow = app.initiate_device_flow(scopes=list(SCOPES))
    if "user_code" not in flow:
        raise RuntimeError(flow.get("error_description") or flow.get("error") or "Device flow initiation failed")
    message = flow.get("message") or f"Open {flow.get('verification_uri', '')} and enter code: {flow['user_code']}"
    print(message, flush=True)
    result = app.acquire_token_by_device_flow(flow)
    if not isinstance(result, dict) or "access_token" not in result:
        detail = result.get("error_description") or result.get("error") if isinstance(result, dict) else None
        raise RuntimeError(detail or "Outlook device login failed")
    _save_cache(settings.outlook_token_path, cache)


def _validate_graph_url(url: str) -> str:
    if not url.startswith("https://graph.microsoft.com/"):
        raise ValueError(f"Unexpected Graph URL: {url}")
    return url


class OutlookConnector(Connector):
    name = "outlook"
    is_mail = True

    @classmethod
    def skip_reason(cls, settings: Any) -> str | None:
        if not settings.outlook_client_id:
            return "skipped (OUTLOOK_CLIENT_ID unset)"
        if not settings.outlook_token_path.is_file():
            return "skipped (run hausvogt outlook-login)"
        return None

    @classmethod
    def from_settings(cls, settings: Any) -> "OutlookConnector":
        return cls(settings)

    def __init__(
        self,
        settings: Any = None,
        *,
        client_id: str | None = None,
        tenant: str | None = None,
        tz: str | tzinfo | None = None,
        data_dir: Path | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        app_factory: Any = msal.PublicClientApplication,
    ):
        self.client_id = client_id if client_id is not None else (settings.outlook_client_id if settings else "")
        self.tenant = tenant if tenant is not None else (settings.outlook_tenant if settings else "organizations")
        raw_tz = tz if tz is not None else (settings.tz if settings else "UTC")
        self.tz = ZoneInfo(raw_tz) if isinstance(raw_tz, str) else raw_tz
        self.tz_name = getattr(self.tz, "key", str(self.tz))
        directory = Path(data_dir if data_dir is not None else settings.data_dir)
        self._token_path = settings.outlook_token_path if (settings and data_dir is None) else directory / "outlook_token.json"
        self._delta_path = directory / "outlook_delta.json"
        self._fired_path = directory / "outlook_fired.json"
        self._transport = transport
        self._app_factory = app_factory
        self._token_lock = asyncio.Lock()
        self._poll_lock = asyncio.Lock()

    def _now(self) -> datetime:
        return datetime.now(_UTC)

    def _acquire_token_sync(self) -> str:
        cache = _load_cache(self._token_path)
        app = self._app_factory(
            self.client_id,
            authority=_authority(self.tenant),
            token_cache=cache,
        )
        accounts = app.get_accounts()
        result = app.acquire_token_silent(list(SCOPES), account=accounts[0] if accounts else None)
        if cache.has_state_changed:
            _save_cache(self._token_path, cache)
        if not isinstance(result, dict) or "access_token" not in result:
            raise RuntimeError("Outlook token unavailable; run hausvogt outlook-login")
        return str(result["access_token"])

    async def _token(self) -> str:
        async with self._token_lock:
            return await asyncio.to_thread(self._acquire_token_sync)

    async def _request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> httpx.Response:
        target = _validate_graph_url(url)
        token = await self._token()
        req_headers = {"Authorization": f"Bearer {token}", **(headers or {})}
        async with httpx.AsyncClient(timeout=15, trust_env=True, transport=self._transport) as client:
            return await client.request(method, target, headers=req_headers, params=params, json=json_body)

    async def _get_json(
        self,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        response = await self._request("GET", url, headers=headers, params=params)
        response.raise_for_status()
        return response.json()

    def _parse_message(self, msg: dict[str, Any]) -> Item:
        sender = format_email_address(msg.get("from"))
        subject = str(msg.get("subject") or "")
        to_list = [format_email_address(r) for r in (msg.get("toRecipients") or [])]
        to_str = ", ".join(entry for entry in to_list if entry)
        body_obj = msg.get("body") or {}
        content = str(body_obj.get("content") or msg.get("bodyPreview") or "")
        is_html = str(body_obj.get("contentType") or "").casefold() == "html"
        cleaned = trim_reply(clean_body(content, html=is_html))[:4000]
        msg_id = str(msg.get("id") or "")
        return Item(
            self.name,
            msg_id,
            f"{sender}: {subject}",
            cleaned,
            {
                "source": self.name,
                "from": sender,
                "subject": subject,
                "to": to_str,
                "date": str(msg.get("receivedDateTime") or ""),
                "message_id": str(msg.get("internetMessageId") or ""),
                "id": msg_id,
            },
        )

    def _load_delta_link(self) -> str | None:
        if not self._delta_path.is_file():
            return None
        try:
            data = json.loads(self._delta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        link = data.get("delta_link") if isinstance(data, dict) else None
        return str(link) if isinstance(link, str) and link.startswith("https://graph.microsoft.com/") else None

    def _save_delta_link(self, delta_link: str) -> None:
        write_private_atomic(self._delta_path, json.dumps({"delta_link": delta_link}).encode("utf-8"))

    async def _poll_mail(self) -> tuple[list[Item], Callable[[], None]]:
        delta_link = self._load_delta_link()
        first_run = delta_link is None
        headers = {"Prefer": 'outlook.body-content-type="text"'}
        if delta_link is not None:
            response = await self._request("GET", delta_link, headers=headers)
            if response.status_code == 410:
                first_run = True
                delta_link = None
            else:
                response.raise_for_status()
                page = response.json()
        if delta_link is None:
            since = (self._now() - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")
            page = await self._get_json(
                f"{_GRAPH_BASE}/me/mailFolders/inbox/messages/delta",
                headers=headers,
                params={"$filter": f"receivedDateTime ge {since}", "$select": _MESSAGE_SELECT, "$top": 50},
            )

        messages: list[dict[str, Any]] = []
        new_delta: str | None = None
        while True:
            for entry in page.get("value") or []:
                # Like the IMAP poll, skip mail the owner already read; delta also reports old mail when it is read.
                if "@removed" not in entry and entry.get("id") and not entry.get("isRead"):
                    messages.append(entry)
            if "@odata.deltaLink" in page:
                new_delta = str(page["@odata.deltaLink"])
                break
            next_link = page.get("@odata.nextLink")
            if not next_link:
                break
            page = await self._get_json(str(next_link), headers=headers)

        if first_run:
            messages = messages[:50]

        def commit():
            if new_delta:
                self._save_delta_link(new_delta)

        return [self._parse_message(msg) for msg in messages], commit

    def _parse_event_dt(self, value: dict[str, Any] | None) -> datetime:
        raw = str((value or {}).get("dateTime") or "")
        if not raw:
            raise ValueError("Missing event dateTime")
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=self.tz)
        return dt

    def _parse_event(self, event: dict[str, Any]) -> dict[str, Any]:
        start_dt = self._parse_event_dt(event.get("start"))
        end_dt = self._parse_event_dt(event.get("end"))
        body_obj = event.get("body") or {}
        content = str(body_obj.get("content") or event.get("bodyPreview") or "")
        is_html = str(body_obj.get("contentType") or "").casefold() == "html"
        description = clean_body(content, html=is_html)
        location_obj = event.get("location") or {}
        return {
            "id": str(event.get("id") or ""),
            "title": str(event.get("subject") or "(untitled event)"),
            "description": description,
            "start": start_dt.isoformat(),
            "end": end_dt.isoformat(),
            "location": str(location_obj.get("displayName") or ""),
            "all_day": bool(event.get("isAllDay", False)),
            "_start_utc": start_dt.astimezone(_UTC),
            "_end_utc": end_dt.astimezone(_UTC),
        }

    async def _calendar_view(
        self,
        start: datetime,
        end: datetime,
        *,
        starts_only: bool = False,
        select: str = _EVENT_SELECT,
    ) -> list[dict[str, Any]]:
        low, high = start.astimezone(_UTC), end.astimezone(_UTC)
        if high <= low:
            return []
        headers = {"Prefer": f'outlook.timezone="{self.tz_name}"'}
        page = await self._get_json(
            f"{_GRAPH_BASE}/me/calendarView",
            headers=headers,
            params={
                "startDateTime": low.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "endDateTime": high.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "$select": select,
                "$orderby": "start/dateTime",
                "$top": 50,
            },
        )
        events: list[dict[str, Any]] = []
        while True:
            for raw in page.get("value") or []:
                if raw.get("isCancelled"):
                    continue
                parsed = self._parse_event(raw)
                start_utc = parsed["_start_utc"]
                end_utc = parsed["_end_utc"]
                if start_utc >= high:
                    continue
                if start_utc < low and (starts_only or end_utc <= low):
                    continue
                events.append(parsed)
            next_link = page.get("@odata.nextLink")
            if not next_link:
                break
            page = await self._get_json(str(next_link), headers=headers)
        events.sort(key=lambda item: item["_start_utc"])
        return events

    @staticmethod
    def _format_events(events: list[dict[str, Any]]) -> str:
        return json.dumps(
            [{k: v for k, v in event.items() if not k.startswith("_")} for event in events],
            ensure_ascii=False,
        )

    async def _poll_calendar(self) -> tuple[list[Item], Callable[[], None]]:
        now = self._now()
        end = now + timedelta(minutes=30, microseconds=1)
        events = await self._calendar_view(now, end, starts_only=True)
        if not events:
            return [], lambda: None
        fired = load_fired_ids(self._fired_path)
        items: list[Item] = []
        for event in events:
            item_id = f"event:{event['id']}+{event['start']}"
            if item_id in fired:
                continue
            items.append(
                Item(
                    self.name,
                    item_id,
                    event["title"],
                    event["description"][:4000],
                    {
                        "source": self.name,
                        "start": event["start"],
                        "end": event["end"],
                        "location": event["location"],
                        "all_day": event["all_day"],
                    },
                )
            )

        def commit():
            if items:
                fired.update(item.id for item in items)
                save_fired_ids(self._fired_path, fired)

        return items, commit

    async def poll_batch(self) -> tuple[list[Item], Callable[[], None]]:
        async with self._poll_lock:
            mail_error = None
            try:
                mail_items, commit_mail = await self._poll_mail()
            except Exception as exc:
                log.warning("Polling outlook mail failed (%s)", type(exc).__name__)
                mail_error = exc
                mail_items, commit_mail = [], lambda: None

            try:
                cal_items, commit_cal = await self._poll_calendar()
            except Exception as exc:
                log.warning("Polling outlook calendar failed (%s)", type(exc).__name__)
                if mail_error is not None:
                    raise mail_error from None
                return mail_items, commit_mail

            if mail_error is not None:
                return cal_items, commit_cal

            def commit():
                commit_mail()
                commit_cal()

            return mail_items + cal_items, commit

    @staticmethod
    def _mail_results(data: dict[str, Any], limit: int) -> str:
        messages = data.get("value") or []
        entries = (
            {"id": str(msg.get("id") or ""), "from": format_email_address(msg.get("from"))[:120],
             "subject": str(msg.get("subject") or "")[:160], "date": str(msg.get("receivedDateTime") or "")[:40]}
            for msg in messages
        )
        return compact_mail_results(entries, limit, len(messages))

    async def outlook_search(self, query: str, folder: str = "", limit: int = 10) -> str:
        limit = max(0, int(limit))
        if not limit:
            return "[]"
        base = f"{_GRAPH_BASE}/me/mailFolders/{quote(folder, safe='')}/messages" if folder else f"{_GRAPH_BASE}/me/messages"
        params: dict[str, Any] = {"$select": _MAIL_HEADERS_SELECT, "$top": limit}
        if query.strip():
            escaped = query.replace('"', '\\"')
            params["$search"] = f'"{escaped}"'
        else:
            params["$orderby"] = "receivedDateTime desc"
        data = await self._get_json(base, params=params)
        return self._mail_results(data, limit)

    async def outlook_read(self, message_id: str) -> str:
        response = await self._request(
            "GET",
            f"{_GRAPH_BASE}/me/messages/{quote(message_id, safe='')}",
            headers={"Prefer": 'outlook.body-content-type="text"'},
            params={"$select": _MESSAGE_SELECT},
        )
        if response.status_code == 404:
            return f"No Outlook message with ID {message_id}"
        response.raise_for_status()
        return json.dumps(asdict(self._parse_message(response.json())), ensure_ascii=False)

    async def outlook_list_unread(self, limit: int = 10) -> str:
        limit = max(0, int(limit))
        if not limit:
            return "[]"
        data = await self._get_json(
            f"{_GRAPH_BASE}/me/mailFolders/inbox/messages",
            params={
                "$filter": "receivedDateTime ge 1900-01-01T00:00:00Z and isRead eq false",
                "$orderby": "receivedDateTime desc",
                "$top": limit,
                "$select": _MAIL_HEADERS_SELECT,
            },
        )
        return self._mail_results(data, limit)

    async def outlook_save_draft(self, to: str, subject: str, body: str, in_reply_to: str | None = None) -> str:
        if in_reply_to:
            response = await self._request(
                "POST",
                f"{_GRAPH_BASE}/me/messages/{quote(in_reply_to, safe='')}/createReply",
                json_body={"comment": body},
            )
            response.raise_for_status()
            return "Saved reply draft in Outlook. The draft was not sent. The owner must open it there and press Send."
        addresses = [(name, addr) for name, addr in getaddresses([to]) if addr and "@" in addr]
        if not addresses:
            raise ValueError("Expected one or more valid To addresses")
        payload = {
            "subject": subject,
            "body": {"contentType": "Text", "content": body},
            "toRecipients": [
                {"emailAddress": {"address": addr, **({"name": name} if name else {})}}
                for name, addr in addresses
            ],
        }
        response = await self._request("POST", f"{_GRAPH_BASE}/me/messages", json_body=payload)
        response.raise_for_status()
        return "Saved draft in Outlook. The draft was not sent. The owner must open it there and press Send."

    async def events_on(self, day: date) -> list[dict[str, Any]]:
        """All events overlapping a local day."""
        start_dt = datetime.combine(day, datetime.min.time(), self.tz)
        end_dt = datetime.combine(day + timedelta(days=1), datetime.min.time(), self.tz)
        events = await self._calendar_view(start_dt, end_dt, select=_EVENT_AGENDA_SELECT)
        return [
            {
                "start": datetime.fromisoformat(event["start"]).astimezone(self.tz),
                "end": datetime.fromisoformat(event["end"]).astimezone(self.tz),
                "all_day": event["all_day"],
                "title": event["title"],
                "location": event["location"],
            }
            for event in events
        ]

    async def outlook_events_between(self, start_date: str, end_date: str) -> str:
        # Models often pass datetimes; like events_between in calendar.py, only the dates count.
        start, end = date.fromisoformat(start_date.strip()[:10]), date.fromisoformat(end_date.strip()[:10])
        if end < start:
            raise ValueError("end_date must be on or after start_date")
        start_dt = datetime.combine(start, datetime.min.time(), self.tz)
        end_dt = datetime.combine(end + timedelta(days=1), datetime.min.time(), self.tz)
        return self._format_events(await self._calendar_view(start_dt, end_dt))

    async def outlook_today(self) -> str:
        day = self._now().astimezone(self.tz).date().isoformat()
        return await self.outlook_events_between(day, day)

    async def outlook_upcoming(self, hours: int = 24) -> str:
        now = self._now()
        return self._format_events(await self._calendar_view(now, now + timedelta(hours=hours), starts_only=True))

    async def health(self) -> str:
        try:
            me = await self._get_json(f"{_GRAPH_BASE}/me", params={"$select": "displayName,mail,userPrincipalName"})
            inbox = await self._get_json(f"{_GRAPH_BASE}/me/mailFolders/inbox", params={"$select": "totalItemCount"})
        except (httpx.HTTPError, RuntimeError, ValueError) as exc:
            return f"outlook unavailable ({type(exc).__name__})"
        name = str(me.get("displayName") or me.get("userPrincipalName") or "connected")
        total = inbox.get("totalItemCount")
        if total is not None:
            return f"ok {name} ({int(total)} messages in inbox)"
        return f"ok {name}, mailbox reachable"

    def tools(self) -> list[Tool]:
        string = {"type": "string"}
        limit = {"type": "integer", "minimum": 1, "default": 10}
        day = {"type": "string", "format": "date"}

        return [
            Tool("outlook_search", "Search Outlook mail for message IDs, senders, subjects and dates. "
                 "Use outlook_read with the message ID for the full text.",
                 tool_schema({"query": string, "folder": string, "limit": limit}, "query"), self.outlook_search),
            Tool("outlook_read", "Read an Outlook email by message ID.",
                 tool_schema({"message_id": string}, "message_id"), self.outlook_read),
            Tool("outlook_list_unread", "List the newest unread Outlook inbox emails.",
                 tool_schema({"limit": limit}), self.outlook_list_unread),
            Tool("outlook_save_draft", "Save a draft in Outlook. Optional in_reply_to is a message ID to reply to. "
                 "The draft is not sent. The owner must open it in Outlook and press Send.",
                 tool_schema({"to": string, "subject": string, "body": string, "in_reply_to": string},
                             "to", "subject", "body"),
                 self.outlook_save_draft),
            Tool("outlook_events_between", "List Outlook calendar events on the given local dates, inclusive.",
                 tool_schema({"start_date": day, "end_date": day}, "start_date", "end_date"),
                 self.outlook_events_between),
            Tool("outlook_today", "List Outlook calendar events on the current local date.",
                 tool_schema({}), self.outlook_today),
            Tool("outlook_upcoming", "List Outlook calendar events starting within the next specified hours.",
                 tool_schema({"hours": {"type": "integer", "minimum": 1, "default": 24}}), self.outlook_upcoming),
        ]
