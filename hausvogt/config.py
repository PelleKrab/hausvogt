"""Hausvogt settings. Process environment overrides the working directory's .env."""

import os
import re
from dataclasses import dataclass, field
from datetime import time
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import dotenv_values


_TRUTHY = {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    ollama_url: str = "http://127.0.0.1:11434"
    model: str = "qwen3:8b"
    num_ctx: int = 16384
    tz: ZoneInfo = ZoneInfo("UTC")
    data_dir: Path = Path("./data")
    poll_minutes: float = 5
    morning_brief: time = time(7, 30)
    evening_wrap: time = time(18)
    quiet_hours: tuple[time, time] = (time(22), time(7))
    imap_host: str = "127.0.0.1"
    imap_port: int = 1143
    imap_user: str = ""
    imap_password: str = field(default="", repr=False)
    mail_provider: str = ""
    calendar_ics_urls: tuple[str, ...] = field(default=(), repr=False)
    outlook_client_id: str = ""
    outlook_tenant: str = "organizations"
    invite_smtp_user: str = ""
    invite_smtp_password: str = field(default="", repr=False)
    invite_to: str = ""
    signal_account: str = ""
    signal_owner: str = ""
    signal_host: str = "127.0.0.1"
    signal_port: int = 19500
    notes_dir: Path | None = None
    triage_single_call: bool = False
    triage_think: bool = False
    embed_model: str = "nomic-embed-text"
    low_folder: str = "Folders/Hausvogt Low"
    notes_folder: str = "Hausvogt"
    mcp_config: Path | None = None
    extra_connectors: tuple[str, ...] = ()
    extra_transports: tuple[str, ...] = ()
    own_addresses: tuple[str, ...] = ()
    ignore_own_email: bool = True

    @property
    def ignored_own_addresses(self) -> frozenset[str]:
        addresses = (self.invite_smtp_user,)
        if self.ignore_own_email:
            addresses += (self.imap_user, *self.own_addresses)
        return frozenset(address.strip().casefold() for address in addresses if address.strip())

    @property
    def low_folder_name(self) -> str:
        return self.low_folder.removeprefix("Folders/")

    @property
    def outlook_token_path(self) -> Path:
        return self.data_dir / "outlook_token.json"

    @property
    def email_configured(self) -> bool:
        return bool(self.imap_host and self.imap_user and self.imap_password)

    @classmethod
    def load(cls, path: Path = Path(".env")) -> "Settings":
        env = {**dotenv_values(path, interpolate=False), **os.environ}

        def value(name: str, default: str = "") -> str:
            return env.get(name) or default

        from .connectors.email import resolve_mail_profile

        quiet_start, quiet_end = value("QUIET_HOURS", "22:00-07:00").split("-")
        imap_host = value("IMAP_HOST", "127.0.0.1")
        imap_port = int(value("IMAP_PORT", "1143"))
        mail_provider = value("MAIL_PROVIDER")
        profile = resolve_mail_profile(mail_provider, imap_host, imap_port)
        settings = cls(
            ollama_url=value("OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/"),
            model=value("MODEL", "qwen3:8b"),
            num_ctx=int(value("NUM_CTX", "16384")),
            tz=ZoneInfo(value("TZ", "UTC")),
            data_dir=Path(value("DATA_DIR", "./data")).expanduser(),
            poll_minutes=float(value("POLL_MINUTES", "5")),
            morning_brief=time.fromisoformat(value("MORNING_BRIEF", "07:30")),
            evening_wrap=time.fromisoformat(value("EVENING_WRAP", "18:00")),
            quiet_hours=(time.fromisoformat(quiet_start), time.fromisoformat(quiet_end)),
            imap_host=imap_host,
            imap_port=imap_port,
            imap_user=value("IMAP_USER"),
            imap_password=value("IMAP_PASSWORD"),
            mail_provider=profile.name if mail_provider else "",
            calendar_ics_urls=tuple(re.sub(r"(?i)^webcals?://", "https://", url.strip().strip("'\""))
                                    for url in value("CALENDAR_ICS_URLS").split(",") if url.strip()),
            outlook_client_id=value("OUTLOOK_CLIENT_ID"),
            outlook_tenant=value("OUTLOOK_TENANT", "organizations"),
            invite_smtp_user=value("INVITE_SMTP_USER"),
            # Google shows app passwords in groups of four separated by spaces.
            invite_smtp_password="".join(value("INVITE_SMTP_PASSWORD").split()),
            invite_to=value("INVITE_TO") or value("IMAP_USER"),
            signal_account=value("SIGNAL_ACCOUNT"),
            signal_owner=value("SIGNAL_OWNER"),
            signal_host=value("SIGNAL_HOST", "127.0.0.1"),
            signal_port=int(value("SIGNAL_PORT", "19500")),
            notes_dir=Path(value("NOTES_DIR")).expanduser() if value("NOTES_DIR") else None,
            triage_single_call=value("TRIAGE_SINGLE_CALL").strip().lower() in {"1", "true", "yes", "on"},
            triage_think=value("TRIAGE_THINK").strip().lower() in _TRUTHY,
            own_addresses=tuple(address.strip().casefold() for address in value("OWN_ADDRESSES").split(",")
                                if address.strip()),
            ignore_own_email=value("IGNORE_OWN_EMAIL", "on").strip().lower() in _TRUTHY,
            embed_model=(env.get("EMBED_MODEL", "nomic-embed-text") or "").strip(),
            low_folder=value("LOW_FOLDER", profile.default_low_folder),
            notes_folder=value("NOTES_FOLDER", "Hausvogt"),
            mcp_config=Path(value("MCP_CONFIG")).expanduser() if value("MCP_CONFIG") else None,
            extra_connectors=tuple(part.strip() for part in value("EXTRA_CONNECTORS").split(",") if part.strip()),
            extra_transports=tuple(part.strip() for part in value("EXTRA_TRANSPORTS").split(",") if part.strip()),
        )
        if not 0 < settings.poll_minutes < float("inf") or settings.num_ctx < 1024:
            raise ValueError("POLL_MINUTES must be positive and NUM_CTX must be at least 1024")
        return settings
