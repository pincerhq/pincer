"""
ToolSelector — keeps each chat turn under ``tool_selection_max`` tools (tool RAG).

Selection applies on every provider, where it can rank (the memory MCP server is connected) or an OpenAI-wire
provider can be reached; an Anthropic-only deployment without the memory server keeps every tool. OpenAI-wire
providers reject a request with more than 128 tools (``tool_selection_max`` is capped at 127 for every wire, so a
conversation's list stays valid after a failover), and on every wire a long tool
list is a large part of each request. When the registry holds more than
``tool_selection_max`` tools, a turn gets, without duplicates:

1. the ``tool_selection_default`` tools (names or fnmatch patterns),
2. every LLM-visible tool of the memory MCP server (``memory_mcp_server``),
3. tools already called in the conversation,
4. the tools that best match the request, ranked by the tool index on the
   memory server (``tool_index_sync``/``tool_index_search``).

1-3 are the head. A fresh selection is the head, then the ranked matches, then the registry in
order, up to ``max - headroom`` tools in registry order, so the same set is always the same prefix.
A head past that is sent whole and said once; the slots it leaves free (fewer than ``headroom``) go
to the best ranked matches, nothing else. A head past ``max`` loses its tail (recent
tools first, then memory tools from the end, then default tools) and says which
once per distinct set. A conversation keeps its list: later turns append the tools
they need at the end (the head tools above that are missing, then as many of the top
``headroom`` ranked matches as fit, fewer where the head leaves fewer slots), so the tools
already sent stay a cached prefix. Only a list that cannot take the head tools it lacks, or
a wanted match it lacks, is selected afresh (issue #357, Q21).

``select`` returns the turn's whole list, in sent order.

The index syncs in the background, so a cold start (model download, first
embedding of every tool) never blocks a turn: until it is ready, and whenever
ranking is unavailable, 1-3 are followed by the rest in registry order. Each
fallback cause is logged once, then at debug.
"""

from __future__ import annotations

import asyncio
import fnmatch
import hashlib
import logging
from typing import TYPE_CHECKING, Any

from pincer.core.log_once import LogOnce, LogOncePerKey
from pincer.mcp.results import raise_on_error, result_json
from pincer.tools.builtin.find_tools import TOOL_NAME as FIND_TOOLS

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence

    from pincer.config import Settings
    from pincer.mcp.manager import MCPClientManager

logger = logging.getLogger(__name__)

_SEARCH_TOOL = "tool_index_search"
_SYNC_TOOL = "tool_index_sync"
_INDEX_DESCRIPTION_CHARS = 1000
_WAITING_FOR_RANKING = (
    "memory MCP server not connected: sending every tool as a list (no deferred mode) until it connects"
)
# How many best matches `search` reports (each with its companions)
_SEARCH_RESULTS = 10
# One search, plus one retry after re-syncing an index the server lost (it is in memory).
_SEARCH_ATTEMPTS = 2


class _Unranked(Exception):
    """Ranking is unavailable this turn for an expected reason; ``level`` is how loudly to say so once."""

    def __init__(self, reason: str, level: int) -> None:
        super().__init__(reason)
        self.level = level


def _index_text(schema: dict[str, Any]) -> str:
    name = schema["name"].replace("__", " ").replace("_", " ")
    description = (schema.get("description") or "")[:_INDEX_DESCRIPTION_CHARS]
    return f"{name}. {description}"


def _index_version(schemas: list[dict[str, Any]]) -> str:
    digest = hashlib.sha256()
    for name, description in sorted((s["name"], s.get("description") or "") for s in schemas):
        digest.update(name.encode())
        digest.update(b"\0")
        digest.update(description.encode())
        digest.update(b"\0")
    return digest.hexdigest()


def _units(names: Iterable[str], companions: Mapping[str, Sequence[str]], registered: set[str]) -> list[list[str]]:
    """Each registered name in `names` as a unit: the name, then its registered companions. A unit is sent
    whole or not at all, so a tool never arrives without the tools it is used with (issue #490: a Docs tool
    brings the ones that find and read a document)."""
    return [[n, *(c for c in companions.get(n, ()) if c in registered and c != n)] for n in names if n in registered]


def _flat(units: Iterable[list[str]]) -> list[str]:
    return list(dict.fromkeys(n for unit in units for n in unit))


def _pack(base: list[str], units: Iterable[list[str]], limit: int) -> list[str]:
    """`base`, then each unit whose missing tools still fit under `limit`, whole, in order (one that does not fit
    is skipped, and a smaller one after it may still fit)."""
    out = list(dict.fromkeys(base))
    present = set(out)
    for unit in units:
        missing = [n for n in dict.fromkeys(unit) if n not in present]
        if missing and len(out) + len(missing) <= limit:
            out.extend(missing)
            present.update(missing)
    return out


def _grown(
    kept: Sequence[str],
    head: list[str],
    wanted: list[list[str]],
    registered: set[str],
    limit: int,
    companions: Mapping[str, Sequence[str]],
) -> list[str] | None:
    """`kept` (minus tools no longer registered) with the turn's new tools appended: the head tools it lacks and
    the companions its own tools lack (a list saved before they had companions is repaired), then each `wanted`
    unit (the ranked tools that can have a slot, with their companions) that fits whole under `limit`. None, and
    the caller selects fresh, when there is no list yet, when the tools it lacks do not fit, or when a wanted unit
    adds something and none fits."""
    live = [n for n in kept if n in registered]
    if not live:
        return None
    present = set(live)
    repair = _flat(_units(live, companions, registered))
    missing = [n for n in dict.fromkeys([*head, *repair]) if n not in present]
    if len(live) + len(missing) > limit:
        return None
    base = [*live, *missing]
    lacking = [u for u in wanted if not set(u) <= set(base)]
    grown = _pack(base, lacking, limit)
    if lacking and len(grown) == len(base):
        return None
    return grown


class ToolSelector:
    """Picks at most ``tool_selection_max`` tool schemas for a chat turn."""

    def __init__(
        self,
        mcp_manager: MCPClientManager | None,
        settings: Settings,
        *,
        unranked_ok: bool = True,
        companions: Callable[[], Mapping[str, Sequence[str]]] | None = None,
    ) -> None:
        """`unranked_ok` False: select only while the memory MCP server can rank (a deployment whose providers
        take any number of tools keeps sending every tool until then, instead of cutting the registry in order).
        `companions` gives each tool's companions (`ToolRegistry.companions`), read on every turn: a recent or
        ranked tool brings its companions with it."""
        self._mcp_manager = mcp_manager
        self._companions = companions or dict
        self._settings = settings
        self._server = settings.memory_mcp_server
        self._unranked_ok = unranked_ok
        self._can_rank_seen = False
        # Said once per episode of waiting for the memory server, then at debug
        self._waiting_log = LogOnce(logger, logging.INFO)
        self._synced_version: str | None = None
        self._sync_task: asyncio.Task[None] | None = None
        self._sync_task_version: str | None = None
        # Causes repeat on every turn until fixed; each is logged once, then at debug.
        self._last_sync_error: str | None = None
        self._last_fallback: str | None = None
        # What each head said about itself (see _fit_head): said once per distinct episode, whichever
        # conversation it came from (one selector serves them all), then at debug.
        self._head_log = LogOncePerKey(logger)

    # ── Public API ────────────────────────────────────────

    def applies(self, schemas: list[dict[str, Any]]) -> bool:
        """Whether `select` trims these schemas: more than the cap, and (see `unranked_ok`) the memory MCP server
        connected. Asked on every turn, so a server that failed to start or comes up later is handled when it does.
        Once the server has been seen connected a drop does not switch selection off, which would change a
        conversation's tool list under it."""
        if len(schemas) <= self._settings.tool_selection_max:
            return False
        if self._unranked_ok:
            return True
        if self._can_rank():
            self._waiting_log.clear()
            return True
        self._waiting_log.log(_WAITING_FOR_RANKING)
        return False

    def _can_rank(self) -> bool:
        if not self._can_rank_seen and self._mcp_manager is not None:
            # The tool index, not just any tool: a server without it (an older image) ranks nothing
            self._can_rank_seen = self._mcp_manager.has_tool(self._server, _SEARCH_TOOL)
        return self._can_rank_seen

    def start_sync(self, schemas: list[dict[str, Any]]) -> None:
        """Warm the index up in the background (no-op when selection doesn't apply or without a server)."""
        if self._mcp_manager is not None and self.applies(schemas):
            self._ensure_sync_task(_index_version(schemas), schemas)

    async def select(
        self,
        schemas: list[dict[str, Any]],
        query: str,
        recent_tool_names: Iterable[str] = (),
        kept: Sequence[str] = (),
    ) -> list[dict[str, Any]]:
        """The turn's tools. `kept` is the conversation's list so far: the turn's new tools (missing
        head tools, then the top `tool_selection_headroom` ranked ones) are appended after it, so the
        tools already sent stay a cached prefix. Past `tool_selection_max`, or with no list yet, the
        tools are selected fresh when the list has no room for one a turn needs (a head tool it lacks, or a
        ranked one among the matches the head leaves slots for), filling to max - headroom in registry order,
        or past that the head and the best matches up to max (issue #357, Q21)."""
        limit = self._settings.tool_selection_max
        if not self.applies(schemas):
            return schemas

        registered = {s["name"] for s in schemas}
        head = self._fit_head(self._head_units(schemas, recent_tool_names))

        fallback: _Unranked | None = None
        ranked: list[str] = []
        if not query.strip():
            fallback = _Unranked("no text to rank on", logging.DEBUG)
        elif self._mcp_manager is None:
            fallback = _Unranked("no memory MCP server", logging.DEBUG)
        else:
            timeout = self._settings.tool_selection_timeout
            try:
                ranked = await asyncio.wait_for(self._ranked(schemas, query, limit), timeout)
            except _Unranked as e:
                fallback = e
            except TimeoutError:
                fallback = _Unranked(f"tool index timed out after {timeout:g}s", logging.WARNING)
            except Exception as e:
                fallback = _Unranked(f"{type(e).__name__}: {e}", logging.WARNING)

        companions = self._companions()
        ranked_units = _units(ranked, companions, registered)
        # The ranked tools that can have a slot: the top `headroom`, or fewer where the head leaves fewer
        ranked_slots = max(0, min(self._settings.tool_selection_headroom, limit - len(set(head))))
        grown = _grown(kept, head, ranked_units[:ranked_slots], registered, limit, companions)
        if grown is not None:
            by_name = {s["name"]: s for s in schemas}
            selected = [by_name[n] for n in grown]
        else:
            # Whatever the ranking leaves free (all of it, without ranking) is filled in registry order,
            # up to the headroom later turns of the conversation append into.
            fill_size = limit - self._settings.tool_selection_headroom
            if len(head) > fill_size:
                # No fresh fill to speak of: the slots the head leaves free (fewer than the headroom) go to the
                # best matches, and nothing else is added in registry order
                names = _pack(head, ranked_units, limit)
            else:
                registry_units = _units((s["name"] for s in schemas), companions, registered)
                names = _pack(head, [*ranked_units, *registry_units], fill_size)
            fill = set(names)
            selected = [s for s in schemas if s["name"] in fill]
        chosen = {s["name"] for s in selected}

        if fallback is None:
            self._last_fallback = None
            dropped = [n for n in registered if n.startswith("google__") and n not in chosen]
            if dropped and logger.isEnabledFor(logging.DEBUG):
                logger.debug("Tool selection left out %d Google tools: %s", len(dropped), ", ".join(sorted(dropped)))
        else:
            self._log_fallback(fallback, [s["name"] for s in schemas if s["name"] not in chosen], len(schemas))
        return selected

    # ── Selection ─────────────────────────────────────────

    def core(self, schemas: list[dict[str, Any]]) -> list[str]:
        """The tools every conversation has whatever it asks: ``find_tools`` (once registered), the
        ``tool_selection_default`` tools, then the memory MCP server's. Deferred mode declares them normally and
        every other tool deferred, so a conversation's picks never name them. It follows only the settings and
        the server's registered tool names (still there while the server reconnects), not the turn, and it is
        whole where the head (``_head``) is cut at the cap: every one of them is declared."""
        registered = [s["name"] for s in schemas]
        registered_set = set(registered)
        # First, so a head cut at the cap never drops it: the way back to a tool the selection left out,
        # whatever the default list
        core: list[str] = [FIND_TOOLS] if FIND_TOOLS in registered_set else []
        for pattern in self._settings.tool_selection_default:
            core.extend(n for n in registered if fnmatch.fnmatchcase(n, pattern))
        if self._mcp_manager is not None:
            core.extend(n for n in self._mcp_manager.tool_names(self._server) if n in registered_set)
        return list(dict.fromkeys(core))

    def _head(self, schemas: list[dict[str, Any]], recent_tool_names: Iterable[str]) -> list[str]:
        """The head's tools, in order: core, then recent tools, each followed by its companions."""
        return _flat(self._head_units(schemas, recent_tool_names))

    def _head_units(self, schemas: list[dict[str, Any]], recent_tool_names: Iterable[str]) -> list[list[str]]:
        """The head as units, each tool with its companions, which `_fit_head` keeps whole."""
        registered_set = {s["name"] for s in schemas}
        head = self.core(schemas)
        head.extend(n for n in recent_tool_names if n in registered_set)
        return _units(dict.fromkeys(head), self._companions(), registered_set)

    async def search(self, schemas: list[dict[str, Any]], query: str) -> list[str]:
        """The few tools that best match `query`, each followed by its companions: what `find_tools` reports.
        Raises `RuntimeError` saying why when nothing can rank (no memory server, no index, a timeout)."""
        if self._mcp_manager is None:
            raise RuntimeError("no memory MCP server to search the tools with")
        registered = {s["name"] for s in schemas}
        timeout = self._settings.tool_selection_timeout
        try:
            ranked = await asyncio.wait_for(self._ranked(schemas, query, _SEARCH_RESULTS), timeout)
        except _Unranked as e:
            raise RuntimeError(str(e)) from None
        except TimeoutError:
            raise RuntimeError(f"tool index timed out after {timeout:g}s") from None
        return _flat(_units(ranked, self._companions(), registered))

    def _fit_head(self, units: list[list[str]]) -> list[str]:
        """The head as sent: whole, unless it passes `tool_selection_max`, which drops its tail (recent tools
        first, then memory tools from the end, then default tools), a unit at a time: a tool is never kept
        without its companions (a unit that does not fit is dropped whole, a later smaller one may fit). Never
        silent: a head past the fresh fill is said once, and a head past the max once per distinct set of dropped
        tools (once per process: a set said before, by another conversation or an earlier turn, goes to debug)."""
        limit = self._settings.tool_selection_max
        headroom = self._settings.tool_selection_headroom
        fill = limit - headroom
        head = _flat(units)
        fitted = head
        episode: tuple[str, ...] | None = None  # None: the head fits the fresh fill
        if len(head) > limit:
            fitted = _pack([], units, limit)
            sent = set(fitted)
            dropped = [n for n in head if n not in sent]
            episode = ("dropped", *dropped)
            message = (
                f"Default, memory and recent tools ({len(head)}) exceed tool_selection_max={limit} — "
                f"dropping: {', '.join(dropped)}; raise tool_selection_max or shorten tool_selection_default"
            )
        elif len(head) > fill:
            episode = ("over_fill",)
            message = (
                f"Default, memory and recent tools ({len(head)}) are more than a fresh tool list fills "
                f"(tool_selection_max {limit} - tool_selection_headroom {headroom} = {fill}): all are sent, "
                f"leaving {limit - len(head)} free slots (fewer than the headroom) for the best ranked matches; "
                "raise tool_selection_max or shorten tool_selection_default"
            )
        if episode is not None:
            self._head_log.log("\0".join(episode), "%s", message)
        return fitted

    async def _ranked(self, schemas: list[dict[str, Any]], query: str, k: int) -> list[str]:
        await self._index_session()  # not connected / no index: no sync task, no index call
        version = _index_version(schemas)
        if self._synced_version != version:
            task = self._sync_task
            if task is not None and not task.done() and self._sync_task_version == version:
                # Started earlier (startup warm-up, or a turn that stopped waiting): a long
                # first build must not hold every turn up to the timeout.
                raise _Unranked("tool index is still being built", logging.INFO)
            await self._sync_now(version, schemas)
        for attempt in range(_SEARCH_ATTEMPTS):
            data = await self._call(_SEARCH_TOOL, {"query": query, "k": k, "version": version})
            if not data.get("stale"):
                return [r["name"] for r in data.get("results", [])]
            # The server restarted (its index is in memory) or another sync won the race.
            self._synced_version = None
            if attempt + 1 < _SEARCH_ATTEMPTS:
                await self._sync_now(version, schemas)
        raise RuntimeError("tool index still stale after re-sync")

    def _log_fallback(self, cause: _Unranked, dropped: list[str], total: int) -> None:
        reason = str(cause)
        level = cause.level if reason != self._last_fallback else logging.DEBUG
        self._last_fallback = reason
        logger.log(
            level,
            "Tool selection without ranking (%s) — sending %d of %d tools, the rest in registry order; dropping: %s",
            reason,
            total - len(dropped),
            total,
            ", ".join(dropped),
        )

    # ── Index sync ────────────────────────────────────────

    async def _sync_now(self, version: str, schemas: list[dict[str, Any]]) -> None:
        # asyncio.wait, not await: a turn that stops waiting must not cancel the sync for the next one.
        task = self._ensure_sync_task(version, schemas)
        await asyncio.wait({task})
        task.result()

    def _ensure_sync_task(self, version: str, schemas: list[dict[str, Any]]) -> asyncio.Task[None]:
        task = self._sync_task
        if task is None or task.done() or self._sync_task_version != version:
            task = asyncio.create_task(self._sync(version, schemas, previous=task))
            task.add_done_callback(self._log_sync_failure)
            self._sync_task = task
            self._sync_task_version = version
        return task

    async def _sync(
        self,
        version: str,
        schemas: list[dict[str, Any]],
        previous: asyncio.Task[None] | None,
    ) -> None:
        if previous is not None and not previous.done():
            # Keep syncs ordered so the server ends at the newest version.
            await asyncio.wait({previous})
        tools = [{"name": s["name"], "text": _index_text(s)} for s in schemas]
        stats = await self._call(_SYNC_TOOL, {"tools": tools, "version": version})
        self._synced_version = version
        logger.info("Tool index synced: %s", stats)

    def _log_sync_failure(self, task: asyncio.Task[None]) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is None:
            self._last_sync_error = None
            return
        if isinstance(exc, _Unranked):
            return  # not connected / no index: said once by the turn's fallback log
        cause = f"{type(exc).__name__}: {exc}"
        if cause != self._last_sync_error:
            logger.warning("Tool index sync on MCP server '%s' failed: %s", self._server, cause)
            self._last_sync_error = cause
        else:
            logger.debug("Tool index sync failed again: %s", cause)

    async def _index_session(self) -> Any:
        """The memory server's session, when it is connected and has the tool index."""
        assert self._mcp_manager is not None  # callers check
        try:
            session = await self._mcp_manager.get_session(self._server)
        except ValueError:
            raise _Unranked(f"MCP server '{self._server}' is not connected", logging.WARNING) from None
        if not any(t.name == _SEARCH_TOOL for t in session.tools):
            raise _Unranked(f"MCP server '{self._server}' has no tool index (older image)", logging.INFO)
        return session

    async def _call(self, tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
        session = await self._index_session()
        data = result_json(raise_on_error(await session.call_tool(tool_name, args), tool_name))
        if not isinstance(data, dict):
            raise RuntimeError(f"{tool_name} returned {type(data).__name__}, expected an object")
        return data
