"""Build a lean Agent for the web chat surface.

Like `cli._run_agent`, the web agent registers the full default tool
suite via `pincer.tools.bootstrap.register_default_tools` so Google
Workspace, Microsoft 365, and Slack writes are first-class — without
those, the LLM hallucinates `https://docs.google.com/...` template URLs
that produce a 400 in the browser.

We also wire `request_web_approval` so destructive Google/MS365/Slack
calls trigger an SSE `approval` event that the browser renders as an
inline approval card. The per-request SSE `send_event` is bound to the
agent via a `contextvars.ContextVar` (see `pincer.api.approvals`); no MCP,
no skills, no rate limiter — those stay in the CLI.
"""

from __future__ import annotations

import logging

from pincer.api.approvals import request_web_approval
from pincer.core.agent import Agent
from pincer.core.session import SessionManager
from pincer.llm.cost_tracker import CostTracker
from pincer.tools.bootstrap import register_default_tools
from pincer.tools.registry import ToolRegistry

logger = logging.getLogger(__name__)


async def build_agent_from_settings() -> Agent:
    from pincer.config import get_settings_relaxed
    from pincer.config.pricing import load_price_table
    from pincer.core.compaction import build_compactor
    from pincer.llm.router import LLMRouter, openai_wire_reachable

    settings = get_settings_relaxed()

    session_mgr = SessionManager(settings.db_path)
    await session_mgr.initialize()

    cost_tracker = CostTracker(settings.db_path, settings.daily_budget_usd, load_price_table())
    await cost_tracker.initialize()

    router = LLMRouter()
    llm = router.get_llm()

    tools = ToolRegistry()
    report = register_default_tools(tools, settings)
    logger.info("Web agent tools registered: %s (total=%d)", report, len(tools.list_tools()))

    agent = Agent(
        settings=settings,
        llm=llm,
        session_manager=session_mgr,
        cost_tracker=cost_tracker,
        tool_registry=tools,
        approval_callback=request_web_approval,
        compactor=build_compactor(settings, router, cost_tracker, session_mgr, None),
    )
    if settings.tool_selection_enabled and openai_wire_reachable(settings):
        from pincer.tools.selection import ToolSelector

        # No MCP here: no ranking and no memory tools, so selection only keeps the default and recent
        # tools first when the registry outgrows the cap, instead of the first 128 in registry order.
        # Without an OpenAI-wire provider nothing forces a trim, and the agent sends every tool.
        # Companions keep a Google Docs tool with the ones that find and read a document (issue #490); find_tools
        # is not registered, since with no index it could find nothing. Built only where a wire caps the tools.
        agent.tool_selector = ToolSelector(None, settings, unranked_ok=True, companions=tools.companions)
    return agent
