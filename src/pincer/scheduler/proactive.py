"""
Proactive agent — morning briefing and custom actions.

Generates a daily briefing with:
1. Weather (OpenWeatherMap API)
2. Calendar (today's events through the Google service factory, in the calendar's zone)
3. Email (the owner's own mailbox, through the email tools; left out without one)
4. News (NewsAPI)

Users customize via briefing_configs table.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from pincer.config import get_settings
from pincer.db.engine import get_database_url
from pincer.integrations.google.calendar_render import render_agenda
from pincer.integrations.google.calendar_source import CalendarSource
from pincer.integrations.google.tools_calendar import calendar_today, fetch_events
from pincer.services.scheduler import BriefingConfigService

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from pincer.core.agent import Agent

logger = logging.getLogger(__name__)


class ProactiveAgent:
    """Generates proactive messages — briefings, notifications."""

    def __init__(self, db_path: Path, agent: Agent | None = None) -> None:
        self._db_path = str(db_path)
        self._briefing_config: BriefingConfigService | None = None
        self._http = httpx.AsyncClient(timeout=15)
        self._agent = agent
        self._calendar_source = CalendarSource("the morning briefing")

    async def close(self) -> None:
        await self._http.aclose()

    async def ensure_table(self) -> None:
        """Ensure the briefing_configs table is at head (see pincer.db.migrations)."""
        self._briefing_config = await BriefingConfigService.for_path(Path(self._db_path))

    @property
    def _config(self) -> BriefingConfigService:
        """The service, built on first use for callers that skip `ensure_table`."""
        if self._briefing_config is None:
            self._briefing_config = BriefingConfigService(get_database_url(Path(self._db_path)))
        return self._briefing_config

    # ── Main briefing generator ──────────────────

    async def generate_briefing(
        self,
        pincer_user_id: str,
        action: dict[str, Any] | None = None,
        channel: str = "telegram",
    ) -> str:
        config = await self._get_briefing_config(pincer_user_id)
        sections = json.loads(config.get("sections", '["weather","calendar","email","news"]'))

        parts = [f"Good morning! Briefing for {datetime.now().strftime('%A, %B %d')}:\n"]

        section_builders: dict[str, Callable[[], Awaitable[str]]] = {
            "weather": lambda: self._weather(config.get("weather_location", "Berlin,DE")),
            "calendar": self._calendar,
            "email": lambda: self._email(pincer_user_id),
            "news": lambda: self._news(
                json.loads(config.get("news_topics", '["technology"]')),
            ),
        }

        for section in sections:
            try:
                builder = section_builders.get(section)
                if builder:
                    parts.append(await builder())
            except Exception:
                logger.exception("Briefing section '%s' failed", section)
                parts.append(f"[{section.title()}]: Unavailable\n")

        parts.append("---\nHave a great day!")
        return "\n".join(parts)

    async def _weather(self, location: str) -> str:
        settings = get_settings()
        api_key = settings.openweathermap_api_key.get_secret_value()
        if not api_key:
            return "Weather: API key not configured\n"
        try:
            resp = await self._http.get(
                "https://api.openweathermap.org/data/2.5/weather",
                params={"q": location, "appid": api_key, "units": "metric"},
            )
            resp.raise_for_status()
            d = resp.json()
            return (
                f"Weather — {location}\n"
                f"  {d['weather'][0]['description'].capitalize()}, "
                f"{d['main']['temp']:.0f}C "
                f"(feels {d['main']['feels_like']:.0f}C)\n"
                f"  Humidity: {d['main']['humidity']}% | Wind: {d['wind']['speed']} m/s\n"
            )
        except Exception as e:
            logger.error("Briefing weather failed: %s", e)
            return "Weather: Unavailable\n"

    async def _calendar(self) -> str:
        """Today's events (the calendar's own day and zone), or why there are none."""
        factory = self._calendar_source.factory()
        if factory is None:
            return "Calendar: Not connected\n"
        try:
            day = await calendar_today(factory)
            page = await fetch_events(factory, time_min=day.isoformat(), time_max=day.isoformat())
            return render_agenda(page.events, page.zone, day) + "\n"
        except Exception:
            logger.exception("Briefing calendar failed")
            return "Calendar: Unavailable\n"

    async def _email(self, pincer_user_id: str) -> str:
        """The owner's unread mail from their own `primary` mailbox; nothing
        while that mailbox is incomplete."""
        try:
            from pincer.tools.builtin.email_tools.tools import account_for, email_check

            account = await account_for(pincer_user_id, get_database_url(Path(self._db_path)))
            if account is None:
                return ""
            result = await email_check(limit=3, account=account)
            if isinstance(result, str):
                return f"Email\n{result}\n"
            return "Email: No data\n"
        except Exception as e:
            logger.error("Briefing email failed: %s", e)
            return "Email: Unavailable\n"

    async def _news(self, topics: list[str]) -> str:
        settings = get_settings()
        api_key = settings.newsapi_key.get_secret_value()
        if not api_key:
            return "News: API key not configured\n"
        try:
            resp = await self._http.get(
                "https://newsapi.org/v2/top-headlines",
                params={
                    "q": " OR ".join(topics),
                    "language": "en",
                    "pageSize": 5,
                    "apiKey": api_key,
                },
            )
            resp.raise_for_status()
            articles = resp.json().get("articles", [])
            if not articles:
                return "News — No headlines\n"
            lines = ["News — Headlines:"]
            for a in articles[:5]:
                if a.get("title"):
                    source = a.get("source", {}).get("name", "")
                    lines.append(f"  - {a['title']} ({source})")
            return "\n".join(lines) + "\n"
        except Exception as e:
            logger.error("Briefing news failed: %s", e)
            return "News: Unavailable\n"

    # ── Config management ────────────────────────

    async def _get_briefing_config(self, pincer_user_id: str) -> dict[str, Any]:
        return await self._config.get_or_create(pincer_user_id)

    async def update_briefing_config(
        self,
        pincer_user_id: str,
        **kwargs: Any,
    ) -> None:
        await self._config.update(pincer_user_id, **kwargs)

    # ── Custom action handler (for scheduler) ────

    async def run_custom_action(
        self,
        pincer_user_id: str,
        action: dict[str, Any],
        channel: str = "telegram",
    ) -> str:
        prompt = action.get("prompt", "")
        if not prompt:
            return "Custom action has no prompt configured."

        if self._agent is None:
            logger.warning("run_custom_action: no Agent wired — using stub response")
            return f"Custom action: {prompt}"

        try:
            return await self._agent.run_headless(
                prompt=prompt,
                user_id=pincer_user_id,
                channel=channel,
                channel_name=channel,
                allowed_tools=action.get("allowed_tools"),
            )
        except Exception:
            logger.exception("run_custom_action: run_headless failed")
            return f"Sorry, I couldn't complete the scheduled task: {prompt[:200]}"
