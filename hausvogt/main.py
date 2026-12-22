"""Console entry points for the service, diagnostics, and terminal chat."""

import argparse
import asyncio
import importlib
import inspect
import logging
from contextlib import closing
from typing import Any

import httpx

from .agent import Agent
from .config import Settings
from .connectors.base import Connector
from .llm import Ollama
from .memory import Memory
from .scheduler import Scheduler
from .style import WritingStyle, learn_style
from .transport import Transport

log = logging.getLogger(__name__)

_BUILTIN_CONNECTORS: tuple[tuple[str, str], ...] = (
    ("email", "hausvogt.connectors.email:EmailConnector"),
    ("calendar", "hausvogt.connectors.calendar:CalendarConnector"),
    ("notes", "hausvogt.connectors.notes:NotesConnector"),
    ("outlook", "hausvogt.connectors.outlook:OutlookConnector"),
)
_MCP_CONNECTOR = ("mcp", "hausvogt.connectors.mcp:MCPConnector")
_BUILTIN_TRANSPORTS: tuple[tuple[str, str], ...] = (
    ("signal", "hausvogt.signal_bot:SignalBot"),
)


class FanoutSender:
    """Deliver to every configured transport and return message IDs or delivery status."""

    def __init__(self, senders):
        self.senders = senders

    async def __call__(self, text: str, keyboard: list | None = None) -> bool | list[int]:
        result, _ = await self.send_with_channels(text, keyboard)
        return result

    async def send_with_channels(self, text: str, keyboard: list | None = None) -> tuple[bool | list[int], list[str]]:
        delivered = False
        timestamps, channels = [], []
        for transport in self.senders:
            try:
                result = await transport.send(text, keyboard=keyboard)
                if isinstance(result, list):
                    timestamps.extend(result)
                if result is not False:
                    delivered = True
                    channels.append(getattr(transport, "name", ""))
            except Exception as exc:
                log.warning("Notifying via %s failed (%s)",
                            type(transport).__name__, type(exc).__name__)
        return timestamps or delivered, channels


def fanout_sender(senders):
    return FanoutSender(senders)


def _load_entrypoint(spec: str) -> Any:
    """Import ``module:Class`` from the active Python environment."""
    module_name, sep, attr_path = spec.partition(":")
    if not sep or not module_name or not attr_path:
        raise ValueError(f"Expected module:Class, got {spec!r}")
    obj: Any = importlib.import_module(module_name)
    for attr in attr_path.split("."):
        obj = getattr(obj, attr)
    return obj


def _build_registry(
    entries: list[tuple[str | None, str]],
    settings: Settings,
) -> tuple[list[Any], dict[str, str]]:
    instances = []
    problems: dict[str, str] = {}
    for default_name, spec in entries:
        name = default_name or spec
        try:
            cls = _load_entrypoint(spec)
            if default_name is None:
                cls_name = getattr(cls, "name", None)
                name = cls_name if isinstance(cls_name, str) and cls_name else spec
            reason = cls.skip_reason(settings)
            if reason is not None:
                problems[name] = reason
                continue
            instances.append(cls.from_settings(settings))
        except Exception as exc:
            problems[name] = f"unavailable ({type(exc).__name__})"
    return instances, problems


def build_connectors(settings: Settings) -> tuple[list[Connector], dict[str, str]]:
    """Build built-in connectors plus any ``EXTRA_CONNECTORS`` (comma-separated ``module:Class``).

    Security note: ``EXTRA_CONNECTORS`` imports and executes arbitrary code from the Python venv.
    """
    entries: list[tuple[str | None, str]] = list(_BUILTIN_CONNECTORS)
    if settings.mcp_config is not None:
        entries.append(_MCP_CONNECTOR)
    entries.extend((None, spec) for spec in settings.extra_connectors)
    instances, problems = _build_registry(entries, settings)
    for connector in list(instances):
        if hasattr(connector, "mail_connectors"):
            try:
                instances.extend(connector.mail_connectors(settings))
            except Exception as exc:
                problems[connector.name] = f"unavailable ({type(exc).__name__})"
    return instances, problems


def build_transports(settings: Settings) -> tuple[list[Transport], dict[str, str]]:
    """Build built-in transports plus any ``EXTRA_TRANSPORTS`` (comma-separated ``module:Class``).

    Security note: ``EXTRA_TRANSPORTS`` imports and executes arbitrary code from the Python venv.
    """
    entries: list[tuple[str | None, str]] = list(_BUILTIN_TRANSPORTS)
    entries.extend((None, spec) for spec in settings.extra_transports)
    return _build_registry(entries, settings)


async def doctor(settings: Settings, llm: Ollama, connectors: list[Connector], problems: dict[str, str]):
    try:
        models = await llm.models()
        model = llm.model if ":" in llm.model.rsplit("/", 1)[-1] else f"{llm.model}:latest"
        status = "pulled" if llm.model in models or model in models else "not pulled"
        print(f"Ollama: reachable; {llm.model} {status}")
    except Exception as exc:
        print(f"Ollama: unavailable ({type(exc).__name__}); model check skipped")
    if not (settings.signal_account and settings.signal_owner):
        print("Signal: skipped (SIGNAL_ACCOUNT/SIGNAL_OWNER unset)")
    else:
        try:
            _, writer = await asyncio.wait_for(asyncio.open_connection(settings.signal_host, settings.signal_port), 5)
            writer.close()
            print("Signal: daemon reachable")
        except Exception as exc:
            print(f"Signal: daemon unavailable ({type(exc).__name__})")
    for name, status in problems.items():
        print(f"{name}: {status}")
    private = (settings.imap_user, settings.imap_password, settings.invite_smtp_password,
               *settings.calendar_ics_urls)
    for connector in connectors:
        try:
            async with asyncio.timeout(15):
                status = await connector.health()
            for secret in private:
                if secret:
                    status = status.replace(secret, "[redacted]")
        except Exception as exc:
            status = f"unavailable ({type(exc).__name__})"
        print(f"{connector.name}: {status}")


async def terminal(agent: Agent):
    print("Hausvogt terminal chat. Enter /exit to quit.")
    while True:
        try:
            text = (await asyncio.to_thread(input, "You: ")).strip()
        except EOFError:
            break
        if text in ("/exit", "/quit"):
            break
        if text:
            reply = await agent.chat(text)
            print(f"Hausvogt: {reply.text}")
            for action in reply.actions:
                print(f"{action.preview()}\nAsk for this in Signal to approve it.")


async def _close_connectors(connectors: list[Connector]) -> None:
    for connector in connectors:
        close = getattr(connector, "close", None)
        if close is None:
            continue
        try:
            result = close()
            if inspect.isawaitable(result):
                await result
        except Exception as exc:
            log.warning("Closing connector %s failed (%s)", connector.name, type(exc).__name__)


async def _main(command: str, settings: Settings, limit: int | None = None):
    if command == "outlook-login":
        if not settings.outlook_client_id:
            raise SystemExit("Set OUTLOOK_CLIENT_ID before running outlook-login.")
        from .connectors.outlook import outlook_login

        await asyncio.to_thread(outlook_login, settings)
        return
    async with httpx.AsyncClient(timeout=120, trust_env=False) as client:
        connectors, problems = build_connectors(settings)
        try:
            if command == "learn-style":
                email = next((connector for connector in connectors if connector.name == "email"), None)
                if email is None:
                    raise SystemExit("Style learning requires configured IMAP access.")
                learner = Ollama(client, settings.ollama_url, settings.model, min(settings.num_ctx, 16384))
                count = await learn_style(WritingStyle(settings.data_dir), email, learner, limit)
                print(f"Processed {count} new Sent messages.")
                return
            llm = Ollama(client, settings.ollama_url, settings.model, settings.num_ctx)
            if command == "doctor":
                await doctor(settings, llm, connectors, problems)
                return
            for name, status in problems.items():
                log.info("%s: %s", name, status)
            with closing(Memory(settings.data_dir, settings.tz)) as memory:
                agent = Agent(settings, llm, memory, connectors)
                if command == "chat":
                    await terminal(agent)
                    return
                transports, transport_problems = build_transports(settings)
                for name, status in transport_problems.items():
                    log.info("%s: %s", name, status)

                send = fanout_sender(transports) if transports else None
                scheduler = Scheduler(settings, agent, connectors, send)
                async with asyncio.TaskGroup() as tasks:
                    tasks.create_task(scheduler.run())
                    for transport in transports:
                        tasks.create_task(transport.run(agent, scheduler))
        finally:
            await _close_connectors(connectors)


def main():
    parser = argparse.ArgumentParser(prog="hausvogt")
    parser.add_argument("command", choices=("run", "doctor", "chat", "learn-style", "outlook-login"))
    parser.add_argument("--limit", type=int, help="maximum number of unseen Sent messages to learn from")
    args = parser.parse_args()
    if args.limit is not None and (args.command != "learn-style" or args.limit < 1):
        parser.error("--limit requires learn-style and a positive integer")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    # httpx request logs can include secret calendar links in the URL.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        settings = Settings.load()
    except (ValueError, KeyError, OSError) as exc:
        parser.exit(2, f"Invalid Hausvogt configuration ({type(exc).__name__}). Check .env.example.\n")
    try:
        asyncio.run(_main(args.command, settings, args.limit))
    except Exception as exc:
        if args.command == "outlook-login":
            parser.exit(1, f"Outlook login failed ({type(exc).__name__}). See docs/OUTLOOK.md.\n")
        if args.command != "learn-style":
            raise
        # IMAP and model errors may embed private input.
        parser.exit(1, f"Style learning failed ({type(exc).__name__}). Check IMAP and Ollama, then retry.\n")
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
