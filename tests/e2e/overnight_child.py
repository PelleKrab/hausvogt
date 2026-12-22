"""Run the production CLI with a fixture clock and loopback invite delivery."""
import asyncio
import os
from datetime import datetime
from pathlib import Path

from hausvogt import agent, main, scheduler
from hausvogt.connectors import calendar, email, invites, notes

CONTROL = Path(os.environ["E2E_CONTROL"])
CLOCK = CONTROL / "clock"
REQUEST = CONTROL / "request"
RESPONSE = CONTROL / "response"


class DateTimeType(type):
    def __instancecheck__(cls, instance):
        return isinstance(instance, datetime)


class FixtureDateTime(datetime, metaclass=DateTimeType):
    @classmethod
    def now(cls, tz=None):
        instant = datetime.fromisoformat(CLOCK.read_text())
        return instant.astimezone(tz) if tz is not None else instant.replace(tzinfo=None)


class ControlledScheduler(scheduler.Scheduler):
    async def run(self):
        # Poll the real connectors once on boot. Further polls and each scheduled
        # tick are dispatched by the driver so observations don't mix.
        await super()._poll_connector(next(connector for connector in self.connectors
                                          if connector.name == "email"))
        (CONTROL / "boot-poll-complete").touch()
        commands = {
            "email": lambda: self._poll_connector(next(connector for connector in self.connectors
                                                       if connector.name == "email")),
            "calendar": lambda: self._poll_connector(next(connector for connector in self.connectors
                                                           if connector.name == "calendar")),
            "notifications": self.notify_once,
            "brief": self.scheduled_brief_once,
            "brief morning": lambda: self.brief_at(self.settings.morning_brief),
            "brief evening": lambda: self.brief_at(self.settings.evening_wrap),
        }
        while True:
            if REQUEST.exists():
                name = REQUEST.read_text()
                REQUEST.unlink()
                await commands[name]()
                pending = RESPONSE.with_suffix(".next")
                pending.write_text(name)
                pending.replace(RESPONSE)
            await asyncio.sleep(0.1)

    async def brief_at(self, at):
        now = self.now().replace(hour=at.hour, minute=at.minute, second=at.second, microsecond=0)
        await self.scheduled_brief_once(now)


for module in (agent, scheduler, calendar, email, notes):
    module.datetime = FixtureDateTime
main.Scheduler = ControlledScheduler
invites.SMTP_HOST = "127.0.0.1"
invites.SMTP_PORT = int(os.environ["SMTP_PORT"])

if __name__ == "__main__":
    main.main()
