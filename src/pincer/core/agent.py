"""
The core agent brain — implements a ReAct (Reason + Act) loop.

Flow:
1. Receive user message
2. Load session history
3. Send to LLM with available tools
4. If LLM returns tool_call -> execute -> feed result -> goto 3
5. If LLM returns text -> return to user
6. Save session
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
from collections.abc import Awaitable, Callable, Collection, Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Literal

from pincer.config.llm import STRUCTURED_CALL_EFFORT, STRUCTURED_CALL_THINKING, call_effort, call_thinking
from pincer.config.pricing import TokenUsage
from pincer.core.approval import ApprovalOutcome, approval_tool_message, as_outcome
from pincer.core.clock import CALL_TIMEZONE_KEY, current_time_block
from pincer.core.compaction import (
    BLANK_REPLY_PROMPT,
    LastRequest,
    SentRequest,
    choose_halving_cut,
    droppable_share,
    kept_summaries,
)
from pincer.core.log_once import LogOnce
from pincer.core.onboarding import (
    EXTRACTION_PROMPT_TEMPLATE,
    LANGUAGE_TOOL_HINT,
    ONBOARDING_FOLLOWUP_INSTRUCTION,
    ONBOARDING_QUESTION_EN,
    PREFERRED_LANGUAGE_NOTE,
    PROFILE_USAGE_INSTRUCTION,
)
from pincer.db.ids import new_id
from pincer.exceptions import (
    BudgetCheckFailedError,
    LLMError,
    LLMOutputTruncatedError,
    ToolNotFoundError,
    ToolReportedError,
)
from pincer.integrations.google.calendar_render import CalendarReplyZones
from pincer.llm.base import (
    BaseLLMProvider,
    ImageContent,
    LLMMessage,
    LLMResponse,
    MessageRole,
    ToolCall,
    ToolPlan,
    ToolResult,
    prompt_cache_session,
)
from pincer.llm.cost_tracker import record_response
from pincer.llm.images import UnreadableImage, prepare_image
from pincer.llm.model_params import model_max_output_tokens
from pincer.llm.router import LLMRouter, plan_voice_turn
from pincer.memory.base import (
    PINCER_MEMORY_ASSISTANT_RESPONSE_PREFIX,
    PINCER_MEMORY_USER_REQUEST_PREFIX,
)
from pincer.memory.profile import get_preferred_language
from pincer.services.onboarding import FailedReadsRule
from pincer.tools.approval import asks_for_consent, consent_flags_set
from pincer.tools.builtin.find_tools import HINT as FIND_TOOLS_HINT
from pincer.tools.builtin.find_tools import POOL_CONTEXT_KEY as FIND_TOOLS_POOL_KEY
from pincer.tools.builtin.find_tools import TOOL_NAME as FIND_TOOLS
from pincer.tools.builtin.find_tools import found_tools
from pincer.tools.builtin.language_pref import TOOL_NAME as LANGUAGE_TOOL_NAME
from pincer.tools.outcome import did_something
from pincer.tools.path_sandbox import SandboxDenied
from pincer.utils.shield import shielded
from pincer.voice.localtime import get_voice_timezone
from pincer.voice.outbound import APPOINTMENT_TOOL_NAME, placed_call_sid
from pincer.voice.outbound import TOOL_NAME as CALL_TOOL_NAME
from pincer.voice.truncation import TruncationAction, decide_voice_truncation

# Signature: (tool_name, arguments, user_id, channel) -> outcome.
# A plain bool still works: True is approved, False is denied.
ApprovalCallback = Callable[[str, dict[str, Any], str, str], Awaitable[bool | ApprovalOutcome]]

# Signature: (phase, tool_name, arguments, user_id, channel) -> None
# phase is "start" (before execution) or "end" (after execution, success or error).
ToolEventCallback = Callable[[str, str, dict[str, Any], str, str], Awaitable[None]]

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Sequence

    from pincer.config import Settings
    from pincer.config.llm import ReasoningEffort, ThinkingMode
    from pincer.core.compaction import Compactor
    from pincer.core.session import Session, SessionManager
    from pincer.llm.cost_tracker import CostTracker
    from pincer.mcp.manager import MCPClientManager
    from pincer.mcp.server import PincerMCPServer
    from pincer.memory.base import BaseMemoryBackend
    from pincer.services.skills import SkillService
    from pincer.tools.registry import ToolRegistry
    from pincer.tools.selection import ToolSelector

logger = logging.getLogger(__name__)


_MAX_CONSECUTIVE_ERRORS = 3
_HEADLESS_LLM_ERROR_TEXT = "Sorry, I couldn't complete this scheduled action due to an LLM error."
# A headless run's answer to a tool call that sets a consent flag (tools.approval.CONSENT_FLAGS).
_HEADLESS_CONSENT_REFUSAL = (
    "Not done: {flags} needs the user's consent, and this run has no user to ask. Do not set it; "
    "report the problem (for an overlap, which events collide) in your answer instead."
)
_BUDGET_REACHED_TEXT = (
    "Warning: Daily budget limit reached. Limit: ${limit:.2f}. I'll be back tomorrow, or you can increase the limit."
)
_HEADLESS_BUDGET_REACHED_TEXT = (
    "Warning: Daily budget limit reached. Limit: ${limit:.2f}. Could not complete this scheduled action."
)
_HEADLESS_BUDGET_CHECK_FAILED_TEXT = (
    "Warning: Could not check the daily budget. Could not complete this scheduled action."
)
# Closes the history of a turn the budget stopped after its tool rounds: the model next sees
# its tool results answered, never a dangling one. Not the warning, which is no reply.
_BUDGET_STOPPED_MARKER = "(Stopped before answering: the daily budget was reached.)"
# The daily budget could not be read (PR #366 review): before a turn it is refused with
# `BudgetCheckFailedError`; mid-turn it stops like a budget stop (fails closed) with its own
# marker. The client gets this text either way (the web API's 503 or stream `error`).
_BUDGET_CHECK_FAILED_TEXT = (
    "Warning: Could not check the daily budget, so I stopped before answering. Please try again."
)
_BUDGET_CHECK_FAILED_MARKER = "(Stopped before answering: the daily budget could not be checked.)"
# A call turn whose model repeats this many tool calls it already made ends
# with TOOL_NO_PROGRESS instead of another round (issue #300).
_MAX_DUPLICATE_TOOL_CALLS = 2
# Tools called in this many latest session messages stay in a chat turn's tool set.
_RECENT_TOOL_MESSAGES = 20
# Chars of the previous assistant message / a loaded skill added to the tool-ranking query.
_SELECTION_EXTRA_CHARS = 500
_LOAD_SKILL_TOOL = "load_skill"
_CALL_TOOL = CALL_TOOL_NAME
# The tools whose result names a call they placed
_DIALING_TOOLS = frozenset({_CALL_TOOL, APPOINTMENT_TOOL_NAME})
_MAX_SANITIZE_ATTEMPTS = 2
# How many times a turn cuts its history in half and retries when the endpoint says it is too long
_MAX_SHRINK_ATTEMPTS = 4
# What the providers say when a request is over the model's window (lowercase): Anthropic's 400
# "prompt is too long" and its 413 on size, OpenAI / Azure / vLLM "context_length_exceeded" and its
# wordings, Groq's "reduce the length", xAI's "maximum prompt length", Gemini's "maximum number of tokens
# allowed", Claude's "input length and `max_tokens` exceed context limit"
_CONTEXT_LENGTH_PHRASES = (
    "prompt is too long",
    "context_length_exceeded",
    "maximum context length",
    "exceeds the context window",
    "reduce the length of the messages",
    "maximum allowed number of bytes",
    "maximum prompt length",
    "exceeds the maximum number of tokens allowed",
    "exceed context limit",
)
# OpenAI's (and vLLM's) wording says how the request was made up: "maximum context length is 32768 tokens.
# However, you requested 33000 tokens (1000 in the messages, 32000 in the completion)"
_CONTEXT_WINDOW = re.compile(r"maximum context length is (\d+) tokens")
_COMPLETION_TOKENS = re.compile(r"(\d+) in the completion")
_MESSAGE_TOKENS = re.compile(r"(\d+) in the messages")
# Claude's wording: "input length and `max_tokens` exceed context limit: 175000 + 32000 > 200000" (the input,
# `max_tokens` (the completion), the window)
_INPUT_PLUS_COMPLETION = re.compile(r"(\d+) \+ (\d+) > (\d+)")
# The result that closes a tool call whose turn died before the tool finished (sent as an error)
_UNREADABLE_PHOTOS_NOTE = "[{count} photo(s) sent with this message could not be read and are not attached]"
_INTERRUPTED_TOOL_RESULT = "(interrupted: the tool did not finish)"
_SESSION_CLEARED_TEXT = "I had a session error and cleared my context. Please resend your message."
# How a web chat turn ends when no request answers its last tools
_MAX_ITERATIONS_TEXT = "Max iterations reached."
_TOOL_FAILURES_TEXT = "I'm having repeated tool failures. Let me respond with what I have."
# Session metadata: the conversation's prompt cache key, a UUIDv7 minted on its first request
# that sends one (issue #357, Q21: never derived from the session id, which names the user)
PROMPT_CACHE_KEY = "prompt_cache_key"
# Session metadata: the names of the tools the conversation sends, in order (a JSON list)
TOOL_LIST_KEY = "tool_list"
# One line per chat turn: its requests' tokens by type, so caching can be watched per turn (issue #357)
_TURN_LOG = (
    "Chat turn: session=%s requests=%d input=%d cache_read=%d cache_write_5m=%d cache_write_1h=%d output=%d cost=$%.6f"
)
# A turn that cannot finish after a tool ran: what the tool did stands, so the user must not be told to
# simply try again (that would book, send or pay twice). True of a tool that only read, too
_STEPS_RAN_THEN_FAILED_TEXT = (
    "Some steps for this already ran, but I couldn't finish my reply. Please check the result before asking again."
)
# Tools that only look up what the model may use: running one is no step of the user's request
_INTERNAL_TOOLS = frozenset({FIND_TOOLS, _LOAD_SKILL_TOOL})
_CALL_PLACED_THEN_FAILED_TEXT = (
    "I placed the call, but then hit an error and could not finish my reply. "
    "The call's result will follow when it ends."
)
# Onboarding: a question still unanswered after this long is closed, empty,
# by the user's next message; and this many replies with no profile in them
# close it too.
_ONBOARDING_ANSWER_WINDOW_S = 24 * 60 * 60
_ONBOARDING_MAX_EMPTY_REPLIES = 2
# Within the window, three failed extraction calls in a row pause reading for an
# hour: each one delays the turn it belongs to (issue #279). Failures two hours
# apart are separate incidents; a retry failing within an hour of a pause's end
# still belongs to its run, and pauses again.
_ONBOARDING_FAILED_READS = FailedReadsRule(max_failures=3, pause_s=60 * 60, run_s=2 * 60 * 60)
# A turn cancelled after waiting this long for the extraction counts as a failed
# one; a healthy call takes a few seconds.
_ONBOARDING_SLOW_READ_S = 15
# Output room for the onboarding answer extraction: a model that thinks spends
# tokens before the JSON (issue #345, Q17)
_ONBOARDING_EXTRACTION_MAX_TOKENS = 1024

# Tools that turn a person's name into a phone number for make_phone_call, in
# the order the model should try them.
_NUMBER_LOOKUP_TOOLS = (
    ("google__search_contacts", "Google Contacts"),
    ("contact_lookup", "saved phone contacts"),
)

# Header of the recalled-memories block. Memories are past conversation text,
# so the model must not present them as facts checked against Contacts etc.
MEMORY_BLOCK_HEADER = (
    "[Relevant memories about this user — recalled from past conversations; "
    "not verified against Contacts, Calendar or other systems]"
)

_GOOGLE_TOOL_CHAIN_HINTS = """
## Google Workspace Tool Chains

### Google Contacts — always verify and name the source
- Never say a person is "saved", "a contact" or "in your contacts" unless google__search_contacts
  returned them in THIS turn. Memories and earlier messages are not proof.
- Always say where a person's details came from: "found in Google Contacts",
  "remembered from our conversation (not in Contacts)", or "not found".
- If a full name finds nothing, search the first name alone and the last name alone before giving up.
- Do not trust an earlier "couldn't find" (in memory or chat history) — search again.
- google__get_contact(resource_name="<ID from search>") gives full details of a found contact.

When the user asks to download or save an email attachment:
1. google__search_messages → find the email (by sender, subject, keywords, "has:attachment")
2. google__get_message → get full details including attachment metadata (attachment_id)
3. google__get_attachment → download the file using message_id + attachment_id from step 2
4. Report the downloaded file to the user

### Searching Google Drive
Use friendly parameters — do NOT write raw Drive API query syntax:
  google__search_drive_files(name="budget")
  google__search_drive_files(name="report", file_type="spreadsheet")
  google__search_drive_files(name="proposal", file_type="document")
  google__search_drive_files(name="Projects", file_type="folder")

The results include file type labels and tell you which tool to use next:
  - Google Sheet → google__get_sheet_values(spreadsheet_id="<ID>")
  - Google Doc   → google__get_doc_content(file_id="<ID>")
  - .xlsx / PDF  → google__download_file(file_id="<ID>")
  - Google Doc/Sheet/Slide (to export) → google__export_google_doc(file_id="<ID>", export_format="pdf")

When the user asks to download or save a file from Google Drive:
1. google__search_drive_files(name="<filename>") → find the file
2. Check the type label in the result:
   - Google Sheet/Doc/Slide → google__export_google_doc(file_id="...", export_format="pdf")
   - PDF, image, ZIP, .xlsx → google__download_file(file_id="...")
3. Both tools save the file to disk and return the path — do NOT use python_exec.

When the user says "export as PDF" or "save as DOCX":
→ google__export_google_doc(file_id="...", export_format="pdf" or "docx")

NEVER use python_exec or shell_exec for Gmail/Google Workspace/Drive operations.
The google__* tools have proper OAuth credentials.
The sandbox does NOT have Google credentials or libraries installed.

When searching for emails with attachments, include "has:attachment" in the query.

When the user asks to upload a local file to Google Drive:
1. If you know the exact path → google__upload_file(file_path="<path>", folder_id="...")
2. If you don't know the path → google__list_local_files(pattern="<name>") to find it
3. If the file was just downloaded → it's in the workspace's downloads/ folder (use the path the download returned)
4. If the file was created by python_exec → it's in the workspace's exec_output/; by file_write → in the workspace
5. If still not found → ask the user for the exact file path

To upload into a specific folder:
1. google__search_drive_files(name="Projects", file_type="folder") → get folder_id
2. google__upload_file(file_path="...", folder_id="<folder_id>")

NEVER use python_exec or shell_exec for Google Drive uploads.
The google__upload_file tool has proper OAuth credentials. The sandbox does NOT.

### Google Sheets — Reading Data
google__get_sheet_values works ONLY on Google Sheets (online). NOT on .xlsx files.
The search result tells you: "Google Sheet" → use get_sheet_values; "Excel (.xlsx)" → download first.

When the user asks to read, show, or display data from a Google Sheet:
1. google__search_drive_files(name="<spreadsheet name>", file_type="spreadsheet") → get spreadsheet_id
2. Optionally: google__list_sheets(spreadsheet_id="...") → get tab/sheet names
3. google__get_sheet_values(spreadsheet_id="...", sheet_name="Budget", columns="A")

Friendly parameter examples (no A1 notation needed):
  - "Show column A from Budget tab"  → sheet_name="Budget", columns="A"
  - "Show columns A through C"       → columns="A:C"
  - "Show rows 1 to 50"              → rows="1:50"
  - "Show B2:D20 from Sheet1"        → range_="Sheet1!B2:D20"
  - "Show all data"                  → just pass spreadsheet_id

If a column returns only 1 row, the data is in OTHER columns — read all columns next:
  google__get_sheet_values(spreadsheet_id="...")

### Google Sheets — Searching
When the user asks to find or locate a value in a spreadsheet:
1. google__search_drive_files(name="<name>", file_type="spreadsheet") → get spreadsheet_id
2. google__search_sheet_values(spreadsheet_id="...", search_value="SH-05")
   → returns cell references like "Sheet1!C14" with row context

NEVER use python_exec for Google Sheets operations.
The sandbox has no gspread, no openpyxl, no pandas Google Sheets support, and no Google credentials.
"""

# The tools _GOOGLE_TOOL_CHAIN_HINTS describes; a turn without any of them
# (a call offering only calendar reads) gets no hints about the rest.
_GOOGLE_HINT_TOOLS = frozenset(
    {
        "google__download_file",
        "google__export_google_doc",
        "google__get_attachment",
        "google__get_doc_content",
        "google__get_message",
        "google__get_contact",
        "google__get_sheet_values",
        "google__list_contacts",
        "google__list_local_files",
        "google__list_sheets",
        "google__search_contacts",
        "google__search_drive_files",
        "google__search_messages",
        "google__search_sheet_values",
        "google__upload_file",
    }
)

_GOOGLE_FALLBACK_PATTERNS = [
    "gmail",
    "googleapiclient",
    "google.auth",
    "google_auth_oauthlib",
    "oauth2client",
    "imap.gmail.com",
    "smtp.gmail.com",
    "googleapis.com",
    "google_tokens.json",
    # Drive download patterns
    "drive.google.com",
    "files().get_media",
    "files().export",
    "mediaiobased",
    "service.files()",
    # Drive upload patterns
    "mediafileupload",
    "files().create(",
    "media_body",
    # Sheets patterns
    "gspread",
    "openpyxl",
    "spreadsheets().values()",
    "spreadsheets().get(",
    "col_values(",
    "row_values(",
    "worksheet(",
    "open_by_key(",
    "open_by_url(",
    # pandas reading Google Sheets or Excel
    "pd.read_excel",
    "read_excel(",
]


class _PairRecovery(StrEnum):
    """What a turn does after a provider rejects its tool pairing."""

    RETRY = "retry"  # the history was repaired; send it again
    CLEARED = "cleared"  # unrepairable; the session was cleared
    RAISE = "raise"  # not a tool-pairing error


def _asks_for_resend(outcome: _PairRecovery, unfinished: str | None) -> bool:
    """Whether a chat turn whose history was rejected ends by asking the user to resend: only when the
    session was cleared and nothing the turn did stands (``unfinished``, see `_TurnProgress.unfinished_text`).
    After a dial the resend would dial again, the cleared session no longer showing the call (issue #354); such
    a turn ends as any failure after a dial or another tool does, with the reply that says so, which the session
    keeps."""
    return outcome is _PairRecovery.CLEARED and unfinished is None


@dataclass
class _Recovery:
    """How a turn has recovered so far from a history the endpoint rejected: how often it retried, one count
    per kind of recovery (the cuts and the tool-pair repair do not draw on each other's allowance), and the
    cut it made.

    A cut is not made on the session: requests are built from `view`, which leaves out the dropped messages
    (and so is a new list each time, from the session as it is), and `settled` cuts the session itself once a
    request went through. A turn that ends any other way, whatever the exit, finds its session as it was."""

    repairs: int = 0
    shrinks: int = 0
    first_kept: LLMMessage | None = None  # the first message of the session that the cut keeps
    kept_summaries: list[LLMMessage] = field(default_factory=list)  # the summaries kept before it

    def view(self, session: Session) -> list[LLMMessage]:
        """The messages a request is built from: the session's, less what the cut drops."""
        if self.first_kept is not None:
            for index, message in enumerate(session.messages):
                if message is self.first_kept:
                    return [*self.kept_summaries, *session.messages[index:]]
        return session.messages

    def settled(self, session: Session) -> None:
        """A request went through with the cut: the session is cut too (saved with the next message)."""
        session.messages = self.view(session)
        self.reset()

    def reset(self) -> None:
        self.first_kept = None
        self.kept_summaries = []


class StreamEventType(StrEnum):
    TEXT = "text"
    TOOL_START = "tool_start"
    TOOL_DONE = "tool_done"
    DONE = "done"


@dataclass(frozen=True, slots=True)
class StreamChunk:
    """A single event in a streaming agent response. A TOOL_DONE of a dial
    that was placed carries its ``call_sid``, so web chat can wait for that
    call's report."""

    type: StreamEventType
    content: str
    call_sid: str = ""
    cost_usd: float = 0.0  # on DONE: the sum of the turn's recorded LLM costs
    budget_reached: bool = False  # on DONE: the budget refused a request; `content` is the budget message
    budget_check_failed: bool = False  # on DONE: the budget could not be read mid-turn; `content` says so
    turn_text: str = ""  # on a budget-stop DONE: everything the turn streamed before the stop


@dataclass(frozen=True, slots=True)
class _BudgetStop:
    """Why an admitted turn stops before its next request."""

    text: str  # what the client gets, never saved
    marker: str  # closes the turn's history after its tool results
    check_failed: bool  # the budget could not be read, rather than reached


def _budget_marker(stop: _BudgetStop) -> LLMMessage:
    """The message closing a budget-stopped turn's history: its marker, flagged `is_error` so the
    transcript shows the turn as cut short (the client got the stop's warning, flagged, instead)."""
    return LLMMessage(role=MessageRole.ASSISTANT, content=stop.marker, is_error=True)


@dataclass(frozen=True, slots=True)
class _Onboarding:
    """One turn's onboarding decision, taken before its user message is appended."""

    prompt: bool  # append the question to this turn's reply
    ingest: bool  # read this message for an answer to the question
    followup: bool = False  # the last reply in this session asked the question: say so to the model
    last_chance: bool = False  # with ingest, past the answer window: close the gate unless this is an answer


_NO_ONBOARDING = _Onboarding(prompt=False, ingest=False)


def _cache_key(session: Session) -> str:
    """The session's prompt cache key, minted and kept in its metadata on first use."""
    key = session.metadata.get(PROMPT_CACHE_KEY)
    if not key:
        key = session.metadata[PROMPT_CACHE_KEY] = new_id()
    return key


def _log_turn(session_id: str, requests: int, usage: TokenUsage, cost: float) -> None:
    logger.info(
        _TURN_LOG,
        session_id,
        requests,
        usage.input_tokens,
        usage.cache_read_tokens,
        usage.cache_write_5m_tokens,
        usage.cache_write_1h_tokens,
        usage.output_tokens,
        cost,
    )


def _reading_onboarding(session: Session, *, last_chance: bool = False) -> _Onboarding:
    """A turn that reads its message for an answer to the question already asked."""
    return _Onboarding(prompt=False, ingest=True, followup=_question_was_last_reply(session), last_chance=last_chance)


def _with_onboarding_question(text: str, *, streamed: bool) -> str:
    """`text` followed by the onboarding question after a blank line. A
    streamed reply was already sent, so it is only extended: the newlines
    still missing are added, and nothing is stripped from it."""
    if not streamed:
        return text.rstrip() + "\n\n" + ONBOARDING_QUESTION_EN
    trailing = len(text) - len(text.rstrip("\n"))
    return text + "\n" * max(0, 2 - trailing) + ONBOARDING_QUESTION_EN


def _no_router_build(name: str, model_hint: str) -> str:
    """``plan_voice_turn``'s build step without an ``LLMRouter``: nothing else can be built."""
    return f"provider {name!r} needs an LLMRouter to be built per call"


@dataclass
class AgentResponse:
    """What the agent returns to the channel."""

    text: str
    cost_usd: float = 0.0
    tool_calls_made: int = 0
    model: str = ""
    # Calls this turn placed, each of which reports back later.
    call_sids: list[str] = field(default_factory=list)
    # The budget refused a request: `text` is the budget message, not a reply, and is not saved.
    budget_reached: bool = False
    # The budget could not be read mid-turn, so the turn stopped (fails closed): no budget was
    # reached, so this is not `budget_reached`; `text` says so, not a reply, and is not saved.
    budget_check_failed: bool = False
    # On a budget stop: the model's own text this turn before it (its tool steps' text), the
    # same text a streamed turn shows; `text` stays the warning for the channels.
    turn_text: str = ""


def _selection_query(text: str, history: list[LLMMessage] | None) -> str:
    """Tool-ranking query: the user's message, then the end of the assistant message it answers.

    A short reply ("yes, do it" / "ja, bitte") to an assistant's proposal says
    nothing about tools on its own; the proposal does. The user's text comes
    first, since the embedding model reads only the start of a long query.
    """
    if not history:
        return text
    messages = history
    # The current user message is already in the history; look before it.
    end = len(messages) - 1 if messages and messages[-1].role == MessageRole.USER else len(messages)
    previous = next(
        (m.content for m in reversed(messages[:end]) if m.role == MessageRole.ASSISTANT and m.content.strip()),
        "",
    )
    return f"{text}\n{previous[-_SELECTION_EXTRA_CHARS:]}" if previous else text


def _loaded_skill(tool_call: ToolCall, result: ToolResult) -> str | None:
    """The text of a skill this tool call loaded, or None.

    load_skill reports failures (unknown name, unreadable files) as a normal
    result starting with "Error", like the other skill tools, not as is_error.
    """
    if tool_call.name != _LOAD_SKILL_TOOL or result.is_error or result.content.startswith("Error"):
        return None
    return result.content


def _note_reselection(tool_call: ToolCall, result: ToolResult, skills: list[str], found: list[str]) -> None:
    """Note what a successful tool call asks the turn's tools to be selected again for: a skill's text it
    loaded (into `skills`), or the tools find_tools reported (into `found`), sent from the next step on."""
    if (skill := _loaded_skill(tool_call, result)) is not None:
        skills.append(skill)
    elif tool_call.name == FIND_TOOLS:
        found.extend(found_tools(result.content))


def _placed_call_sid(tool_name: str, result: ToolResult) -> str:
    """The SID of the call this tool result placed, or "" when none was."""
    if tool_name not in _DIALING_TOOLS or result.is_error:
        return ""
    return placed_call_sid(result.content)


def _schema_names(schemas: list[dict[str, Any]] | None) -> list[str]:
    return [s["name"] for s in schemas or []]


def _unsurfaced(names: Iterable[str], core: Collection[str], history: Iterable[LLMMessage]) -> list[str]:
    """The tools of `names` (a turn's selected list, in its order) that the model has not been given by a
    message of `history`: not core (those are declared normally) and not in the record of any message in it.

    The record of a turn is exactly this, so it heals itself: a message that leaves the history (a shrink, a
    pair repair, a cut, a compaction window taking the place of old messages) takes its record with it, and
    the next turn surfaces what is missing; a list built before the records existed (on the OpenAI wire) is
    surfaced whole by its first turn; a tool that a reselection dropped and ranked again is surfaced once."""
    surfaced = {name for message in history for name in message.tool_additions}
    return [name for name in dict.fromkeys(names) if name not in core and name not in surfaced]


def _record_surfaced(
    core: Collection[str], names: Iterable[str], carrier: LLMMessage, history: Iterable[LLMMessage]
) -> None:
    """Add to the record of `carrier` the tools of `names` that the model has not been given (`_unsurfaced`
    against `history`, `carrier` and in-flight results included). The record only grows: what `carrier` already
    surfaced stays. It is written for a turn's user message, for the last tool result of a step that loaded a
    skill (the provider renders it as one addition after the step's merged tool results, so the tools reach the
    model on the very next request while `tools` and the system prompt stay as they were) and again for the
    request retried after a cut. The record is saved with the next save, in the same write as the kept list."""
    carrier.tool_additions = [*carrier.tool_additions, *_unsurfaced(names, core, history)]


def _adopt_reselection(
    reselected: list[dict[str, Any]],
    current: list[dict[str, Any]] | None,
    plan: ToolPlan | None,
    carrier: LLMMessage,
    history: list[LLMMessage],
) -> tuple[list[dict[str, Any]] | None, bool]:
    """What a turn does with the tools a skill load made it select again: the list to send from now on, and
    whether the caller must rebuild its system prompt (its hints follow the tools sent).

    A list that did not change is kept. Declared deferred (`plan`) the prompt stays and the skill's tools arrive in
    an addition recorded on `carrier`, the last tool result of the step (`_record_surfaced`). The next request
    still sends the turn's thinking, and the API drops what no longer fits it (drop_block)."""
    if not reselected or _schema_names(reselected) == _schema_names(current):
        return current, False
    if plan is None:
        return reselected, True
    _record_surfaced(plan.core, _schema_names(reselected), carrier, history)
    return reselected, False


def _resurface_after_recovery(
    plan: ToolPlan | None,
    tools: list[dict[str, Any]] | None,
    carrier: LLMMessage,
    view: list[LLMMessage],
) -> None:
    """Before a request is retried on the history `view` a recovery made (a cut, a pair repair): the messages
    it dropped took their records with them, and the retry would declare tools no message surfaces. Add to the
    record of `carrier` (the turn's user message, which the recovery never drops) what `view` lacks; what the
    carrier already holds stays. No plan, nothing deferred, nothing to do."""
    if plan is not None:
        _record_surfaced(plan.core, _schema_names(tools), carrier, view)


def _reselect_pool(plan: ToolPlan | None, registry: ToolRegistry) -> list[dict[str, Any]]:
    """The tools a skill load selects among: the registry the turn declared (`plan`) when its tools are deferred,
    else the registry as it is now. A tool that registered since the turn began (a server that finished
    connecting) is not declared in this turn's requests, so a record that surfaced it would name a tool the
    model was never given; the next turn declares it and surfaces it when it is ranked."""
    return plan.registry if plan is not None else registry.get_schemas()


def _prompt_tools(plan: ToolPlan | None, tools: list[dict[str, Any]] | None) -> list[str]:
    """The tools the system prompt advertises: every registered tool when the turn declares its tools deferred
    (the model is given them all, and the prompt must not change as a conversation picks more), else the
    ones sent."""
    return _schema_names(plan.registry if plan is not None else tools)


def _refuse_truncated_output(response: LLMResponse, max_tokens: int) -> None:
    """Raise instead of using a response cut off by max_tokens that cannot be used.

    Two cuts are unusable. A cut-off tool call may have incomplete input, so none of the
    calls run and the assistant turn is not saved. A cut with no text at all means the
    whole budget went on thinking: delivering it would send the user an empty reply.
    Text that was cut off mid-sentence is still delivered. The log names the tools, never
    their arguments.
    """
    if not response.truncated:
        return
    if response.has_tool_calls:
        logger.warning(
            "LLM output cut off at max_tokens (%d of %d tokens); not running tool calls: %s",
            response.output_tokens,
            max_tokens,
            [tc.name for tc in response.tool_calls],
        )
    elif not response.content.strip():
        logger.warning(
            "LLM output cut off at max_tokens (%d of %d tokens) before any text: no reply to deliver",
            response.output_tokens,
            max_tokens,
        )
    else:
        return
    raise LLMOutputTruncatedError(response.output_tokens, max_tokens)


def _acted(tool_call: ToolCall, result: ToolResult) -> bool:
    """Whether a tool call did something for the user, or may have (see `did_something`). An internal lookup
    did not; a dial counts by its SID alone (`_placed_call_sid`)."""
    if tool_call.name in _INTERNAL_TOOLS | _DIALING_TOOLS:
        return False
    return did_something(tool_call.name, result.content, is_error=result.is_error)


@dataclass
class _TurnProgress:
    """What a turn has already done, for the reply it gives when it cannot finish."""

    on_call: bool = False  # a call has its own handling of a turn with nothing to say
    call_sids: list[str] = field(default_factory=list)  # the calls it placed
    acted: bool = False  # another tool did something for the user (never set on a call)
    blank_retried: bool = False  # the model was asked for a reply it left blank

    def record(self, tool_call: ToolCall, result: ToolResult) -> str:
        """Note a finished tool call, before anything that can fail (saving its result, say). Returns the
        SID of the call it placed, or ""."""
        self.acted = self.acted or (not self.on_call and _acted(tool_call, result))
        sid = _placed_call_sid(tool_call.name, result)
        if sid and sid not in self.call_sids:
            self.call_sids.append(sid)
        return sid

    @property
    def unfinished_text(self) -> str | None:
        """What the turn says instead of failing, or None when nothing it did stands (the error is
        raised). A ringing call must reach the channel, which waits for its report; the effects of any
        other tool that ran must reach the user, who would otherwise ask for them again."""
        if self.call_sids:
            return _CALL_PLACED_THEN_FAILED_TEXT
        return _STEPS_RAN_THEN_FAILED_TEXT if self.acted else None


def _consent_refused(tool_call: ToolCall) -> ToolResult:
    """A headless run's refusal of a call that waives a safety check only the user may waive."""
    flags = ", ".join(consent_flags_set(tool_call.arguments))
    return ToolResult(tool_call_id=tool_call.id, content=_HEADLESS_CONSENT_REFUSAL.format(flags=flags), is_error=True)


def _headless_budget_text(stop: _BudgetStop, limit: float) -> str:
    """What a scheduled action reports when the budget stops it."""
    if stop.check_failed:
        return _HEADLESS_BUDGET_CHECK_FAILED_TEXT
    return _HEADLESS_BUDGET_REACHED_TEXT.format(limit=limit)


def _step_separator(streamed: str) -> str:
    """What goes between the text a turn already streamed and a later step's first text: only
    the newlines still missing for a blank line. Nothing before the turn's first text."""
    if not streamed.strip():
        return ""
    trailing = len(streamed) - len(streamed.rstrip("\n"))
    return "\n" * max(0, 2 - trailing)


class _RepeatedCallGuard:
    """The tool calls made so far in one call turn, by name and arguments.

    A call already made this turn is not run again: the gate logs it and the
    model is told so instead (``repeat_result``). Calendar reads that answer
    nothing would otherwise repeat until the iteration limit, each one a
    "moment please".
    """

    def __init__(self, call_gate: Any) -> None:
        self._gate = call_gate
        # (name, canonical args) -> whether the first run was an error
        self._errors: dict[tuple[str, str], bool] = {}
        self.repeats = 0

    @staticmethod
    def _key(tool_call: ToolCall) -> tuple[str, str]:
        from pincer.voice.tool_policy import canonical_json

        # Without the idempotency key: the gate sets it on the recorded call's
        # arguments, so the model's identical retry would never match.
        args = {k: v for k, v in (tool_call.arguments or {}).items() if k != "idempotency_key"}
        return tool_call.name, canonical_json(args)

    def is_repeat(self, tool_call: ToolCall) -> bool:
        return self._key(tool_call) in self._errors

    def record(self, tool_call: ToolCall, result: ToolResult) -> None:
        self._errors[self._key(tool_call)] = result.is_error

    def repeat_result(self, tool_call: ToolCall) -> ToolResult:
        """What the model gets instead of a second run. A repeat of a failed
        call stays an error, so the consecutive-error breaker still counts it."""
        self.repeats += 1
        logger.warning("Repeated tool call skipped: %s (%d this turn)", tool_call.name, self.repeats)
        content = self._gate.repeated_call_result(tool_call.name, tool_call.arguments)
        return ToolResult(tool_call_id=tool_call.id, content=content, is_error=self._errors[self._key(tool_call)])

    @property
    def exhausted(self) -> bool:
        return self.repeats >= _MAX_DUPLICATE_TOOL_CALLS

    def no_progress_line(self) -> str:
        return str(self._gate.prompt("TOOL_NO_PROGRESS"))


def _clean_profile_value(v: Any) -> str | None:
    if v is None:
        return None
    s = str(v).strip()
    if not s or s.lower() in {"null", "none", "n/a", "unknown"}:
        return None
    return s


def _question_was_last_reply(session: Session) -> bool:
    """True when the session's last assistant message is the one that asked the onboarding question."""
    last = next((m for m in reversed(session.messages) if m.role == MessageRole.ASSISTANT), None)
    return last is not None and ONBOARDING_QUESTION_EN in (last.content or "")


def _safe_json_loads(raw: str) -> Any:
    """Parse JSON tolerantly — strip stray markdown fences a model might add."""
    import re

    s = raw.strip()
    s = re.sub(r"^```(?:json)?\s*|\s*```$", "", s, flags=re.MULTILINE).strip()
    try:
        return json.loads(s)
    except Exception:
        return None


def _is_tool_pair_error(e: Exception) -> bool:
    """True when a provider rejected the request over an unpaired tool call.

    Anthropic names `tool_use`/`tool_result`. OpenAI says an assistant
    message's 'tool_calls' "did not have response messages", or that a 'tool'
    message must follow one — matched by phrase, since other OpenAI errors
    (e.g. a malformed id) also mention tool calls.
    """
    msg = str(e)
    return ("tool_use" in msg and "tool_result" in msg) or (
        "'tool_calls'" in msg and ("did not have response messages" in msg or "must be a response to" in msg)
    )


def _is_context_length_error(e: Exception) -> bool:
    """True when a provider rejected the request because the history is over the model's context window (or
    size limit), whatever its wording (see `_CONTEXT_LENGTH_PHRASES`). False when the error itself says the
    completion alone fills the window: no history can be cut small enough."""
    message = str(e).lower()
    if not any(phrase in message for phrase in _CONTEXT_LENGTH_PHRASES):
        return False
    numbers = _context_numbers(message)
    # A completion as big as the window leaves no room for any history: cutting cannot help. Anything less
    # does (the usual case: the messages still fit on their own, but not with the completion beside them)
    return numbers is None or numbers.completion < numbers.window


@dataclass(frozen=True, slots=True)
class _ContextNumbers:
    """What a context-length error says about the request, in tokens: the window, the completion budget
    (`max_tokens`) and, when it says, the input."""

    window: int
    completion: int
    input: int | None

    @property
    def over(self) -> int | None:
        """How far the request is over the window, None when the input is not named."""
        return None if self.input is None else self.input + self.completion - self.window


def _context_numbers(message: str) -> _ContextNumbers | None:
    """The numbers a (lowercased) context-length error names; None when it does not name the window and the
    completion budget."""
    if claude := _INPUT_PLUS_COMPLETION.search(message):
        return _ContextNumbers(int(claude[3]), int(claude[2]), int(claude[1]))
    window, completion = _CONTEXT_WINDOW.search(message), _COMPLETION_TOKENS.search(message)
    if not (window and completion):
        return None
    messages = _MESSAGE_TOKENS.search(message)
    return _ContextNumbers(int(window[1]), int(completion[1]), int(messages[1]) if messages else None)


def _sanitize_tool_pairs(messages: list[LLMMessage]) -> list[LLMMessage]:
    """Remove orphaned tool_use and tool_result messages.

    A call counts as answered only by a result in the run of tool results right
    after its assistant message — OpenAI rejects a result anywhere else, and
    Anthropic wants it in the very next turn. So this strips:
    - assistant tool_use without a following tool_result
    - tool_result not directly after its tool_use (or answering it twice)
    - a repeated tool_use id within one message, past its first occurrence

    Returns `messages` itself when nothing needed stripping.
    """
    clean: list[LLMMessage] = []
    changed = False
    i = 0
    while i < len(messages):
        msg = messages[i]
        if msg.role == MessageRole.TOOL_RESULT:
            # Not inside the result run of an assistant tool-call message.
            logger.warning("Stripping orphaned tool_result %s", msg.tool_call_id)
            changed = True
            i += 1
            continue
        if not (msg.role == MessageRole.ASSISTANT and msg.tool_calls):
            clean.append(msg)
            i += 1
            continue

        end = i + 1
        while end < len(messages) and messages[end].role == MessageRole.TOOL_RESULT:
            end += 1
        results = messages[i + 1 : end]
        # A repeated call id (a compatible server returning duplicate or empty
        # ids) keeps only its first call, paired with its first result.
        answered = {r.tool_call_id for r in results}
        surviving: list[ToolCall] = []
        orphan_ids: list[str] = []
        for tc in msg.tool_calls:
            if tc.id in answered:
                answered.discard(tc.id)
                surviving.append(tc)
            else:
                orphan_ids.append(tc.id)
        if orphan_ids:
            logger.warning("Stripping orphaned tool_use(s): %s", orphan_ids)
            changed = True
            # The rebuilt message keeps the stored one's row: it takes its place in the history
            if surviving:
                clean.append(LLMMessage(role=msg.role, content=msg.content, tool_calls=surviving, stored=msg.stored))
            elif msg.content:
                clean.append(LLMMessage(role=msg.role, content=msg.content, stored=msg.stored))
        else:
            clean.append(msg)

        unanswered = {tc.id for tc in surviving}
        for result in results:
            if result.tool_call_id in unanswered:
                unanswered.discard(result.tool_call_id)
                clean.append(result)
            else:
                logger.warning("Stripping orphaned tool_result %s", result.tool_call_id)
                changed = True
        i = end
    return clean if changed else messages


def _interrupted_results(messages: list[LLMMessage]) -> list[LLMMessage]:
    """The error results that close a history ending in tool calls nobody answered.

    A turn that died mid-tool (a crash, a cancel, a hang-up) leaves its assistant tool-call
    message as the last of the history, with none or only some of its results after it. One
    error result per unanswered call, in call order; none when the history ends otherwise.
    Appending them keeps every earlier message (and the thinking in it) as it was.
    """
    end = len(messages)
    start = end
    while start > 0 and messages[start - 1].role == MessageRole.TOOL_RESULT:
        start -= 1
    if start == 0 or not (messages[start - 1].role == MessageRole.ASSISTANT and messages[start - 1].tool_calls):
        return []
    answered = {m.tool_call_id for m in messages[start:end]}
    return [
        LLMMessage(role=MessageRole.TOOL_RESULT, content=_INTERRUPTED_TOOL_RESULT, tool_call_id=tc.id, is_error=True)
        for tc in messages[start - 1].tool_calls
        if tc.id not in answered
    ]


async def _image_contents(images: list[tuple[bytes, str]] | None) -> tuple[list[ImageContent], int]:
    """The photos a user sent, as the conversation keeps them from now on, and how many were left out.

    Each is prepared once (see `prepare_image`; the original already went to the workspace's uploads), off
    the event loop. One no model can read is left out, never stored: it would stay in the history and
    fail every later request of the session.
    """
    contents: list[ImageContent] = []
    unreadable = 0
    for raw, claimed_type in images or []:
        try:
            photo = await asyncio.to_thread(prepare_image, raw)
        except UnreadableImage:
            logger.warning(
                "A photo could not be read and was left out (%d bytes, claimed as %s)", len(raw), claimed_type
            )
            unreadable += 1
            continue
        contents.append(ImageContent.from_bytes(photo.data, photo.media_type))
    return contents, unreadable


def _with_unreadable_photos(context: str, unreadable: int) -> str:
    """The turn's context block, with a line telling the model that photos did not arrive."""
    if not unreadable:
        return context
    note = _UNREADABLE_PHOTOS_NOTE.format(count=unreadable)
    return f"{context}\n{note}" if context else note


def _log_thinking_dropped(session_id: str, response: LLMResponse) -> None:
    """One WARNING per thinking block the API dropped from the request: the session and the block's
    place in the request, never its content (reasoning is not logged)."""
    for drop in response.thinking_dropped:
        logger.warning(
            "Thinking block dropped by the API: session=%s path=%s reason=%s", session_id, drop.path, drop.reason
        )


def _reply_message(text: str, response: LLMResponse | None) -> LLMMessage:
    """The assistant message that saves a reply: ``text`` as the user got it, with the model's
    output verbatim when it came from ``response`` (see `LLMMessage.from_response`)."""
    if response is None:
        return LLMMessage(role=MessageRole.ASSISTANT, content=text)
    message = LLMMessage.from_response(response, content=text)
    message.tool_calls = []  # a reply is the turn's last message: its response had no tool calls
    return message


@dataclass(frozen=True)
class _Turn:
    """One chat turn's tool context: a UUID7 for log tracing (and calendar
    dedup), plus the user's identity timezone, looked up once per turn, and
    on a phone call the call's (voice) zone. ``session_key`` is the chat
    session the turn runs in, so a call it places can report back into it."""

    turn_id: str
    timezone: str
    call_timezone: str = ""
    session_key: str = ""
    # The tools the turn may send (a scheduled run's allowed tools), for find_tools; None: any registered tool
    tool_pool: tuple[str, ...] | None = None


class Agent:
    """The core Pincer agent."""

    def __init__(
        self,
        settings: Settings,
        llm: BaseLLMProvider,
        session_manager: SessionManager,
        cost_tracker: CostTracker,
        tool_registry: ToolRegistry,
        memory_store: BaseMemoryBackend | None = None,
        compactor: Compactor | None = None,
        approval_callback: ApprovalCallback | None = None,
        tool_event_callback: ToolEventCallback | None = None,
    ) -> None:
        self._settings = settings
        self._llm = llm
        self._sessions = session_manager
        self._costs = cost_tracker
        self._tools = tool_registry
        self._memory = memory_store
        self._compactor = compactor
        # The compaction running per session id, after its turn (see `_schedule_compaction`)
        self._compactions: dict[str, asyncio.Task[None]] = {}
        self._approval_callback = approval_callback
        self._tool_event_callback = tool_event_callback
        self.mcp_manager: MCPClientManager | None = None  # set by cli after startup
        self.mcp_server: PincerMCPServer | None = None  # set by cli after startup
        self.skill_service: SkillService | None = None  # set by cli after startup
        # set by cli after startup; trims chat turns to tool_selection_max tools
        self.tool_selector: ToolSelector | None = None
        # set by cli after startup; supplies each user's own timezone so the
        # clock in the system prompt reads in *their* zone, not the server's
        self.identity_resolver: Any = None
        self.mcp_shell: Any = None  # set by EmbeddedMCPShell.start()
        # (user_id, channel_name) of the most recent message — used by ask_user
        self._last_active: tuple[str, str] | None = None
        # (user_id, channel) of turns between appending the onboarding
        # question and recording it, so a concurrent first turn does not ask too
        self._onboarding_reserved: set[tuple[str, str]] = set()
        # Injected by cli.py: (user_id, channel_name, question) -> answer
        self._ask_user_callback: Callable[[str, str, str], Awaitable[str]] | None = None
        # A dependency failing on every message logs once per outage (WARNING with its traceback,
        # DEBUG repeats, INFO on recovery), not once per message.
        self._mcp_list_outage = LogOnce(logger, recovery="Fetching the MCP server list for prompt recovered")
        self._memory_outage = LogOnce(logger, recovery="Fetching memories for prompt recovered")
        self._language_outage = LogOnce(logger, recovery="Reading the preferred language for prompt recovered")
        self._close_known_outage = LogOnce(logger, recovery="Closing onboarding for known users recovered")
        # Voice calls whose resolved provider/model was already logged (once per call)
        self._voice_model_logged: set[str] = set()

    async def _repair_tool_pairs(self, session: Session) -> bool:
        """Strip orphaned tool pairs from the session and persist it.

        Returns whether anything was stripped. A message it rewrites loses its raw output (it is
        rebuilt from its text and tool calls); the others keep theirs.
        """
        clean = _sanitize_tool_pairs(session.messages)
        if clean is session.messages:
            return False
        logger.info("Repaired orphaned tool pairs (%d -> %d messages)", len(session.messages), len(clean))
        session.messages = clean
        await self._sessions.save(session)
        return True

    async def _open_turn(self, session: Session, user_msg: LLMMessage) -> None:
        """Start a turn: answer the tool calls an earlier turn left open (see `_interrupted_results`), then
        add the user's message, all in one write (every save writes the whole session)."""
        await self._sessions.add_messages(session, [*_interrupted_results(session.messages), user_msg])

    async def _recover_from_rejected_history(
        self, session: Session, error: LLMError, recovery: _Recovery
    ) -> _PairRecovery:
        """Decide how a turn continues after `error`, given the retries `recovery` counts so far; a RETRY
        is counted here.

        A history over the endpoint's window is cut in half (see `_shrink_history`) and sent again, up
        to `_MAX_SHRINK_ATTEMPTS` times: compaction runs only after a request succeeded, so nothing else
        would ever shrink a history no request can carry. The cut reaches the session only once a request
        goes through (`_Recovery.settled`).

        A tool pairing error retries while stripping still changes the history. Once it can't, the
        same request would fail on every later turn too — e.g. Anthropic's "must define tools" for a
        history with tool pairs sent with no tools — so the session is cleared instead.
        """
        if _is_context_length_error(error):
            if recovery.shrinks < _MAX_SHRINK_ATTEMPTS and self._shrink_history(session, recovery, error):
                recovery.shrinks += 1
                return _PairRecovery.RETRY
            return _PairRecovery.RAISE
        if not _is_tool_pair_error(error):
            return _PairRecovery.RAISE
        if recovery.repairs < _MAX_SANITIZE_ATTEMPTS and await self._repair_tool_pairs(session):
            recovery.repairs += 1
            logger.warning("Orphaned tool pair detected, sanitized session (attempt %d)", recovery.repairs)
            return _PairRecovery.RETRY
        logger.warning("Tool pairing still rejected after %d sanitize attempt(s), clearing session", recovery.repairs)
        session.messages = [m for m in session.messages if m.role == MessageRole.SYSTEM]
        recovery.reset()
        await self._sessions.save(session)
        return _PairRecovery.CLEARED

    @staticmethod
    def _shrink_history(session: Session, recovery: _Recovery, error: LLMError) -> bool:
        """Cut about the oldest half off the history the next request is built from (whole turns, the leading
        summary kept): `recovery` remembers the cut, the session is not touched until it works. Runs inside
        the turn, which holds the session's lock. `error` says which wire refused the history, when it is known: what is
        stored from another wire is not sent there, and does not count towards half. False when no earlier turn can
        be dropped, or when the error says the request is over by more than the earlier turns could take off."""
        view = recovery.view(session)
        wire = error.wire or None
        numbers = _context_numbers(str(error).lower())
        # The earlier turns are all a cut can take off (the system prompt and tools, inside the input, make this
        # an upper bound): when they are too small a part of the input, every retry would burn a request
        if (
            numbers
            and numbers.input
            and numbers.over is not None
            and numbers.over > numbers.input * droppable_share(view, wire)
        ):
            logger.warning(
                "Session %s: the endpoint rejected the history as too long, over by %d tokens of %d; the earlier "
                "turns are too small a part of it for a cut to take that off",
                session.session_id,
                numbers.over,
                numbers.input,
            )
            return False
        cut = choose_halving_cut(view, wire)
        if not cut:
            logger.warning(
                "Session %s: the endpoint rejected the history as too long; no earlier turn to drop", session.session_id
            )
            return False
        keep = kept_summaries(view[:cut], view[cut:])
        recovery.first_kept = view[cut]
        recovery.kept_summaries = keep
        logger.warning(
            "Session %s: the endpoint rejected the history as too long; dropped the oldest %d messages",
            session.session_id,
            cut - len(keep),
        )
        return True

    @property
    def tool_registry(self) -> ToolRegistry:
        return self._tools

    async def _ask_user_on_active_channel(self, question: str) -> str:
        """
        Send a question to the user's most-recently active channel and await their reply.

        Called by the MCP server when an external client invokes `pincer_ask_user`.
        Returns the user's response, or a descriptive message on timeout / no channel.
        """
        if not self._ask_user_callback or not self._last_active:
            return "[No active messaging channel — user unreachable]"
        user_id, channel_name = self._last_active
        try:
            return await self._ask_user_callback(user_id, channel_name, question)
        except Exception as e:
            logger.exception("ask_user callback failed")
            return f"[Error contacting user: {e}]"

    @staticmethod
    def _note_request(
        session: Session,
        response: LLMResponse,
        system: str | None,
        tools: list[dict[str, Any]] | None,
        *,
        reasoning_effort: ReasoningEffort | None = None,
        thinking: ThinkingMode | None = None,
        tool_plan: ToolPlan | None = None,
    ) -> None:
        """Remember what the request `response` answers sent and how: the turn's last one decides
        compaction, and a server compaction repeats it (its tool plan too, when the turn declared its tools
        deferred)."""
        _log_thinking_dropped(session.session_id, response)
        overhead = len(system or "") + (len(json.dumps(tools)) if tools else 0)
        request = SentRequest(
            response.provider, response.request_model, system, tools, reasoning_effort, thinking, tool_plan
        )
        session.last_request = LastRequest.measure(
            response.usage.prompt_tokens, session.messages, overhead, request=request
        )

    def _schedule_compaction(self, session: Session) -> None:
        """After a turn: compact the session in the background when its prompt went over the limit."""
        last, session.last_request = session.last_request, None
        if self._compactor is None or last is None or not self._compactor.due(last):
            return
        running = self._compactions.get(session.session_id)
        if running is not None and not running.done():
            return
        task = asyncio.create_task(self._compact(self._compactor, session, last))
        self._compactions[session.session_id] = task
        task.add_done_callback(lambda done: self._compaction_done(session.session_id, done))

    def _compaction_done(self, key: str, task: asyncio.Task[None]) -> None:
        if self._compactions.get(key) is task:
            del self._compactions[key]

    @staticmethod
    async def _compact(compactor: Compactor, session: Session, last: LastRequest) -> None:
        try:
            await compactor.compact(session, last)
        except Exception:
            logger.warning("Compacting session %s failed", session.session_id, exc_info=True)

    async def wait_compactions(self) -> None:
        """Wait for every compaction still running."""
        while pending := [task for task in self._compactions.values() if not task.done()]:
            await asyncio.gather(*pending)

    async def cancel_compactions(self) -> None:
        """Stop every compaction still running (shutdown): a cancelled one leaves its session as it was."""
        tasks = list(self._compactions.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def handle_message(
        self,
        user_id: str,
        channel: str,
        text: str,
        images: list[tuple[bytes, str]] | None = None,
        channel_user_id: str | None = None,
        channel_name: str | None = None,
        extra_system: str | None = None,
        session_key: str | None = None,
        memory: bool = True,
    ) -> AgentResponse:
        """Run one turn in its session; the arguments are described on ``_handle_message``.

        ``session_key`` is the exact session key, overriding ``channel:user_id`` (voice: one
        session per call, see ``stream_voice_turn``; web chat: one per conversation).
        Onboarding is per user and channel whichever session the turn runs in, see
        ``_onboarding_for_turn``.
        """
        async with self._sessions.turn(user_id, channel, session_key) as session:
            with prompt_cache_session(lambda: _cache_key(session)):
                result = await self._handle_message(
                    user_id,
                    channel,
                    text,
                    images,
                    channel_user_id,
                    channel_name,
                    extra_system,
                    memory,
                    session=session,
                )
        self._schedule_compaction(session)
        return result

    async def _handle_message(
        self,
        user_id: str,
        channel: str,
        text: str,
        images: list[tuple[bytes, str]] | None = None,
        channel_user_id: str | None = None,
        channel_name: str | None = None,
        extra_system: str | None = None,
        memory: bool = True,
        *,
        session: Session,
    ) -> AgentResponse:
        """
        Main entry point: process a user message and return agent's response.

        Args:
            user_id: Canonical pincer_user_id
            channel: Session key (used for session isolation).  For most
                channels this is the channel name.  For channels where the
                session key differs from the channel name (e.g. Teams per-thread
                keys), pass the session key here and the stable channel name via
                ``channel_name``.
            text: User's message text
            images: Optional list of (raw_bytes, media_type) tuples
            channel_user_id: Stable channel-specific user ID (e.g. phone number,
                Telegram numeric ID).  Used to tag memories with both
                ``user:{user_id}`` and ``user:{channel_name}:{channel_user_id}``
                so records are findable by either identifier, and passed to
                tool execution so channel-bound tools (``send_file``,
                ``send_image``) address the user's real channel ID instead of
                the cross-channel canonical ``user_id``.
            channel_name: Stable channel name for memory tagging when it differs
                from the session key.  Defaults to ``channel`` when omitted.
            extra_system: Channel-supplied system-prompt addition for this turn
                (e.g. voice live-call rules in the call language).
            memory: False for a request that is not the user talking to Pincer
                (a call summary, a knowledge-base question): no long-term
                memory is searched or written (the session is not summarized
                into one either), and onboarding is neither asked nor read from
                it. The turn still runs as ``user_id`` in its session, which
                is marked memory-free for good: every later turn in it runs
                without memory too, whatever it asks, so the memory-free
                exchanges never reach a summary. A memory-free session does
                not count toward the user being known to onboarding.
        """
        self._last_active = (user_id, channel_name or channel)
        # A refused turn is no turn: nothing is persisted, its user message included (PR #366 review)
        if not await self._turn_admitted():
            _log_turn(session.session_id, 0, TokenUsage(), 0.0)
            return AgentResponse(
                text=_BUDGET_REACHED_TEXT.format(limit=self._settings.daily_budget_usd), budget_reached=True
            )
        memory = self._memory_for_turn(session, memory)
        onboarding = (
            await self._onboarding_for_turn(session, user_id, channel, channel_name=channel_name)
            if memory
            else _NO_ONBOARDING
        )

        # Build user message
        img_contents, unreadable = await _image_contents(images)

        turn = await self._begin_turn(user_id, session_key=session.session_id)
        read_language = memory and (channel_name or channel) != "voice"
        # Both are memory round trips: run them together (the language goes in the system prompt)
        context, language = await asyncio.gather(
            self._turn_context(user_id, text, memory=memory, user_timezone=turn.timezone),
            self._preferred_language(user_id, read=read_language),
        )
        user_msg = LLMMessage(
            role=MessageRole.USER,
            content=text,
            images=img_contents,
            context=_with_unreadable_photos(context, unreadable),
        )
        await self._open_turn(session, user_msg)

        # Inject the onboarding followup instruction only on the turn right
        # after the reply that asked the question.
        extra_parts = [ONBOARDING_FOLLOWUP_INSTRUCTION] if onboarding.followup else []
        if extra_system:
            extra_parts.append(extra_system)
        # Get tool schemas. In call context (Sprint 11) the bound in-call gate
        # owns the EXACT tool set — the blocking voice path (guard regeneration,
        # harness) must never see more than the streaming path does.
        from pincer.voice.in_call_tools import current_gate

        call_gate = current_gate()
        tool_plan: ToolPlan | None = None
        selects = False  # the turn's one answer to `_selection_applies`, given where the tools are selected
        if not self._tools.has_tools:
            tool_schemas = None
        elif call_gate is not None:
            tool_schemas = call_gate.filter_schemas(self._tools.get_schemas()) or None
        else:
            registry = self._tools.get_schemas()
            selects = self._selection_applies(registry)
            if selects:
                # Before the record is written: a message the loop's repair removes takes its record with it,
                # and the tools it surfaced would count as given (the loop repairs again, with nothing left to do)
                await self._repair_tool_pairs(session)
            tool_schemas = await self._turn_tools(session, registry, text, selects=selects)
            tool_plan = self._record_and_plan(registry, tool_schemas, user_msg, session.messages, selects)
        logger.debug(
            "Tools available (%d): %s",
            len(tool_schemas or []),
            [t.get("name") for t in (tool_schemas or [])],
        )

        async def build_prompt(tool_names: list[str] | None, language: str | None) -> str:
            return await self._build_system_prompt(
                user_id, extra_system="\n\n".join(extra_parts) or None, tool_names=tool_names, language=language
            )

        # The hints follow the tools this turn sends, in a call too: a prompt
        # that advertises a tool the model was not given gets the nearest
        # offered tool called in its place (issue #300). Declared deferred, every tool is given (the picks
        # arrive in addition messages) and the prompt is built from the whole registry, the same for the
        # whole conversation.
        system_prompt = await build_prompt(_prompt_tools(tool_plan, tool_schemas), language)

        total_cost = 0.0
        turn_usage = TokenUsage()
        turn_requests = 0
        tool_calls_count = 0
        turn_text = ""  # the tool steps' text, joined as a streamed turn shows it
        final_text = ""
        budget_stop: _BudgetStop | None = None
        last_response: LLMResponse | None = None
        reply_response: LLMResponse | None = None  # the response whose text is the final answer
        done = _TurnProgress(on_call=call_gate is not None or (channel_name or channel) == "voice")
        calendar_zones = CalendarReplyZones()
        consecutive_errors = 0
        recovery = _Recovery()
        repeats = _RepeatedCallGuard(call_gate) if call_gate is not None else None

        # ── ReAct Loop ───────────────────────────────────
        last_iteration = self._settings.max_tool_iterations - 1
        try:
            for iteration in range(self._settings.max_tool_iterations):
                # Checked again after every request, tool rounds included: the call that
                # crossed the limit was recorded, the next one is never made.
                if turn_requests and (budget_stop := await self._budget_stop()) is not None:
                    final_text = budget_stop.text
                    break

                # Proactive sanitization: fix orphaned pairs before they reach the API
                if await self._repair_tool_pairs(session):
                    # A message it removed (a step's last result, say) took its record with it
                    _resurface_after_recovery(tool_plan, tool_schemas, user_msg, recovery.view(session))

                try:
                    response: LLMResponse = await self._llm.complete(
                        messages=recovery.view(session),
                        tools=tool_schemas,
                        system=system_prompt,
                        tool_plan=tool_plan,
                    )
                    last_response = response
                    recovery.settled(session)
                    self._note_request(session, response, system_prompt, tool_schemas, tool_plan=tool_plan)
                    # The image stays in the history for good (see `_image_contents`): dropping
                    # it would change the history under the turn's thinking blocks.
                except LLMError as e:
                    outcome = await self._recover_from_rejected_history(session, e, recovery)
                    if outcome is _PairRecovery.RETRY:
                        _resurface_after_recovery(tool_plan, tool_schemas, user_msg, recovery.view(session))
                        continue
                    if _asks_for_resend(outcome, done.unfinished_text):
                        final_text = _SESSION_CLEARED_TEXT
                        break
                    # A cleared session after a tool ran goes on to the reply that says so (see `_asks_for_resend`)
                    raise

                total_cost += await self._record_cost(response, session.session_id)
                turn_usage += response.usage
                turn_requests += 1
                _refuse_truncated_output(response, self._settings.max_tokens)

                # If the LLM wants to use tools
                if response.has_tool_calls:
                    if response.content.strip():
                        turn_text += _step_separator(turn_text) + response.content
                    logger.info(
                        "LLM requested tools: %s",
                        [tc.name for tc in response.tool_calls],
                    )
                    # Save the assistant's tool-call message
                    assistant_msg = LLMMessage.from_response(response)
                    await self._sessions.add_message(session, assistant_msg)

                    # Execute each tool
                    iteration_had_error = False
                    skills_loaded: list[str] = []
                    found: list[str] = []  # tools find_tools reported this step
                    ran_new_call = False
                    for tool_call in response.tool_calls:
                        tool_calls_count += 1
                        if repeats is not None and repeats.is_repeat(tool_call):
                            result = repeats.repeat_result(tool_call)
                        elif call_gate is not None:
                            result = await self._execute_call_tool(
                                tool_call,
                                user_id,
                                channel,
                                channel_user_id,
                                call_gate,
                                channel_name=channel_name,
                                turn=turn,
                            )
                            if repeats is not None:
                                repeats.record(tool_call, result)
                            ran_new_call = True
                        else:
                            result = await self._execute_tool(
                                tool_call, user_id, channel, channel_name, channel_user_id, turn=turn
                            )

                        done.record(tool_call, result)
                        result_msg = LLMMessage(
                            role=MessageRole.TOOL_RESULT,
                            content=result.content
                            if result.is_error
                            else calendar_zones.record(tool_call.name, result.content),
                            tool_call_id=result.tool_call_id,
                        )
                        await self._sessions.add_message(session, result_msg)

                        if result.is_error:
                            iteration_had_error = True
                        else:
                            _note_reselection(tool_call, result, skills_loaded, found)

                    # A batch that also ran a new call goes back to the model, which
                    # has not seen that result yet.
                    if repeats is not None and repeats.exhausted and not ran_new_call:
                        final_text = repeats.no_progress_line()
                        break

                    if (skills_loaded or found) and call_gate is None:
                        reselected = await self._reselect_mid_turn(
                            _reselect_pool(tool_plan, self._tools),
                            text,
                            session.messages,
                            skills_loaded,
                            session,
                            selects=selects,
                            found=found,
                        )
                        tool_schemas, rebuild_prompt = _adopt_reselection(
                            reselected, tool_schemas, tool_plan, result_msg, session.messages
                        )
                        if rebuild_prompt:
                            # Read again: the turn may have changed it (set_preferred_language)
                            language = await self._preferred_language(user_id, read=read_language)
                            system_prompt = await build_prompt(_schema_names(tool_schemas), language)

                    if iteration_had_error:
                        consecutive_errors += 1
                        if consecutive_errors >= _MAX_CONSECUTIVE_ERRORS:
                            logger.warning("Circuit breaker: %d consecutive tool errors", consecutive_errors)
                            final_text = (
                                response.content
                                if response.content.strip()
                                else "I'm having repeated tool failures. Let me respond with what I have."
                            )
                            break
                    else:
                        consecutive_errors = 0

                    # Continue loop — LLM will see tool results
                    continue

                if not done.on_call and not response.content.strip():
                    await self._ask_for_blank_reply(session, response, done, last_step=iteration == last_iteration)
                    continue

                # No tool calls — we have the final answer
                final_text = calendar_zones.apply(response.content)
                reply_response = response if final_text == response.content else None
                break
            else:
                # Loop exhausted
                final_text = (
                    last_response.content
                    if last_response and last_response.content.strip()
                    else "I seem to be going in circles. Let me give you what I have so far."
                )
        except Exception:
            unfinished = done.unfinished_text
            if unfinished is None:
                raise
            # An error, whatever raised it, would hide what the turn did
            logger.exception("Turn failed after its tools ran (placed calls: %s)", done.call_sids)
            final_text = unfinished
            reply_response = None

        # ── Save the reply, with the warm question on a fresh session ──────
        # A budget stop is no reply: it is neither saved, remembered, nor asked after; only the
        # marker closes the history after the turn's tool results (PR #366 review)
        reply = ""
        if budget_stop is not None:
            await self._sessions.add_message(session, _budget_marker(budget_stop))
        else:
            final_text = await self._save_chat_reply(
                done, session, onboarding, user_id, channel, final_text, streamed=False, response=reply_response
            )
            reply = final_text

        # ── Onboarding: parse the user's reply and close the gate ─────────
        # Not after a failed budget check: that turn fails closed, so no further paid request
        if onboarding.ingest and not (budget_stop is not None and budget_stop.check_failed):
            await self._ingest_onboarding_reply(text, user_id, channel, onboarding)

        if memory and reply:
            await self._store_exchange(user_id, channel_name or channel, channel_user_id, text, reply)

        _log_turn(session.session_id, turn_requests, turn_usage, total_cost)
        return AgentResponse(
            text=final_text,
            cost_usd=total_cost,
            tool_calls_made=tool_calls_count,
            model=last_response.model if last_response else "",
            call_sids=done.call_sids,
            budget_reached=budget_stop is not None and not budget_stop.check_failed,
            budget_check_failed=budget_stop is not None and budget_stop.check_failed,
            turn_text=turn_text if budget_stop is not None else "",
        )

    async def run_headless(
        self,
        prompt: str,
        user_id: str,
        channel: str,
        *,
        channel_name: str | None = None,
        channel_user_id: str | None = None,
        allowed_tools: list[str] | None = None,
        max_iterations: int | None = None,
    ) -> str:
        """Run a prompt through the LLM with tool access, outside any session.

        For proactive/scheduled work (see ``ProactiveAgent.run_custom_action``)
        — no ``Session`` is created or persisted, no long-term memory is
        searched or written, and no onboarding logic runs. Tool calls execute
        with ``skip_approval=True`` since there's no live user to approve
        anything; the one-time consent is the ``schedule_create`` call that
        set this prompt up in the first place.

        ``allowed_tools``, when given, restricts which tool schemas the LLM
        even sees (enforced by omission, not by intercepting calls after the
        fact) — ``None`` means the full tool surface, same as live chat.
        """
        # Before any setup: a refused run selects no tools and reads no memory (PR #366 review)
        if (stop := await self._budget_stop()) is not None:
            return _headless_budget_text(stop, self._settings.daily_budget_usd)
        messages: list[LLMMessage] = [LLMMessage(role=MessageRole.USER, content=prompt)]

        candidates = self._tools.get_schemas() if self._tools.has_tools else None
        if candidates is not None and allowed_tools is not None:
            candidates = [s for s in candidates if s.get("name") in allowed_tools] or None
        selects = candidates is not None and self._selection_applies(candidates)
        tool_schemas = (await self._select_tools(candidates, prompt)) if candidates is not None else None
        # Declared deferred like a chat turn (the allowed subset is the registry), the record on the one user message
        tool_plan = (
            self._record_and_plan(candidates, tool_schemas, messages[0], messages, selects)
            if candidates is not None and tool_schemas is not None
            else None
        )
        # A run limited to allowed_tools: find_tools reports only those, the ones it can send
        pool = tuple(_schema_names(candidates)) if candidates is not None and allowed_tools is not None else None
        turn = await self._begin_turn(user_id, tool_pool=pool)
        # No session, so no cache to keep: the time stays in this run's own prompt
        time_block = current_time_block(self._settings, turn.timezone)
        system_prompt = await self._build_system_prompt(
            user_id, extra_system=time_block, tool_names=_prompt_tools(tool_plan, tool_schemas)
        )

        final_text = ""
        last_response: LLMResponse | None = None
        calendar_zones = CalendarReplyZones()
        consecutive_errors = 0
        iterations = max_iterations or self._settings.max_tool_iterations

        for _iteration in range(iterations):
            # Checked again after every request (each later iteration follows one)
            if _iteration and (stop := await self._budget_stop()) is not None:
                return _headless_budget_text(stop, self._settings.daily_budget_usd)
            try:
                response: LLMResponse = await self._llm.complete(
                    messages=messages,
                    tools=tool_schemas,
                    system=system_prompt,
                    tool_plan=tool_plan,
                )
                last_response = response
            except LLMError:
                logger.exception("run_headless: LLM call failed")
                return _HEADLESS_LLM_ERROR_TEXT

            _log_thinking_dropped("headless", response)
            await self._record_cost(response, None)

            try:
                _refuse_truncated_output(response, self._settings.max_tokens)
            except LLMOutputTruncatedError:
                # Already logged by the guard; keep this method's no-raise contract.
                return _HEADLESS_LLM_ERROR_TEXT

            if response.has_tool_calls:
                messages.append(LLMMessage.from_response(response))

                iteration_had_error = False
                skills_loaded: list[str] = []
                found: list[str] = []  # tools find_tools reported this step
                for tool_call in response.tool_calls:
                    result = (
                        _consent_refused(tool_call)
                        if asks_for_consent(tool_call.arguments)
                        else await self._execute_tool(
                            tool_call, user_id, channel, channel_name, channel_user_id, skip_approval=True, turn=turn
                        )
                    )
                    messages.append(
                        LLMMessage(
                            role=MessageRole.TOOL_RESULT,
                            content=result.content
                            if result.is_error
                            else calendar_zones.record(tool_call.name, result.content),
                            tool_call_id=result.tool_call_id,
                        )
                    )
                    if result.is_error:
                        iteration_had_error = True
                    else:
                        _note_reselection(tool_call, result, skills_loaded, found)

                if (skills_loaded or found) and candidates is not None:
                    # From the allowed_tools subset only, like the first selection.
                    reselected = await self._reselect_mid_turn(
                        candidates, prompt, messages, skills_loaded, selects=selects, found=found
                    )
                    tool_schemas, rebuild_prompt = _adopt_reselection(
                        reselected, tool_schemas, tool_plan, messages[-1], messages
                    )
                    if rebuild_prompt:
                        system_prompt = await self._build_system_prompt(
                            user_id, extra_system=time_block, tool_names=_schema_names(tool_schemas)
                        )

                if iteration_had_error:
                    consecutive_errors += 1
                    if consecutive_errors >= _MAX_CONSECUTIVE_ERRORS:
                        logger.warning(
                            "run_headless: circuit breaker after %d consecutive tool errors", consecutive_errors
                        )
                        return (
                            response.content
                            if response.content
                            else "I ran into repeated tool failures completing this scheduled action."
                        )
                else:
                    consecutive_errors = 0

                continue

            final_text = calendar_zones.apply(response.content)
            break
        else:
            final_text = (
                last_response.content
                if last_response and last_response.content
                else "I seem to be going in circles trying to complete this scheduled action."
            )

        return final_text

    async def handle_message_stream(
        self,
        user_id: str,
        channel: str,
        text: str,
        images: list[tuple[bytes, str]] | None = None,
        channel_user_id: str | None = None,
        session_key: str | None = None,
        memory: bool = True,
    ) -> AsyncGenerator[StreamChunk]:
        from contextlib import aclosing

        session: Session | None = None
        try:
            async with (
                self._sessions.turn(user_id, channel, session_key) as session,
                aclosing(
                    self._handle_message_stream(
                        user_id, channel, text, images, channel_user_id, memory, session=session
                    )
                ) as stream,
            ):
                with prompt_cache_session(lambda: _cache_key(session)):
                    async for chunk in stream:
                        yield chunk
        finally:
            # Also when the client stops reading after DONE
            if session is not None:
                self._schedule_compaction(session)

    async def _store_exchange(
        self, user_id: str, tag_channel: str, channel_user_id: str | None, text: str, reply: str
    ) -> None:
        """Store the turn's exchange as a memory for future retrieval, on either path. A failure is
        logged and never fails the turn."""
        if self._memory is None:
            return
        try:
            extra_tags = [f"user:{tag_channel}:{channel_user_id}"] if channel_user_id else None
            await self._memory.store_memory(
                user_id=user_id,
                content=(
                    f"{PINCER_MEMORY_USER_REQUEST_PREFIX}: {text}\n{PINCER_MEMORY_ASSISTANT_RESPONSE_PREFIX}: {reply}"
                ),
                category="exchange",
                extra_tags=extra_tags,
            )
        except Exception:
            logger.debug("Failed to store exchange memory", exc_info=True)

    async def _save_interrupted(self, session: Session, streamed: str) -> None:
        """Save what a step had streamed when its client went away, once, as an assistant message
        flagged `is_error` (the history people read shows it as cut short). Shielded: the turn is
        being cancelled, and the save must not be."""
        message = LLMMessage(role=MessageRole.ASSISTANT, content=streamed, is_error=True)
        failure = f"Could not save the reply cut short in {session.session_id}"
        # Logged by `shielded` itself, which still sees the failure once this turn is gone
        with contextlib.suppress(Exception):
            await shielded(self._sessions.add_message(session, message), logger=logger, failure=failure)

    async def _turn_admitted(self) -> bool:
        """False when the daily budget refuses the turn before its first request.

        A budget that cannot be read refuses it too, as a `BudgetCheckFailedError` (the web
        API's 503 or stream `error`): no request is sent and nothing is persisted (PR #366 review).
        """
        try:
            return not await self._costs.budget_reached()
        except Exception as e:
            logger.error("Daily budget check failed: the turn is refused before any request", exc_info=True)
            raise BudgetCheckFailedError(_BUDGET_CHECK_FAILED_TEXT) from e

    async def _budget_stop(self) -> _BudgetStop | None:
        """Checked after each request of an admitted turn (and before a headless run's setup):
        None to go on, or why it stops.

        A budget that cannot be read stops the turn too, before another paid request
        (fails closed); a call it already placed is still reported (PR #366 review).
        """
        try:
            if not await self._costs.budget_reached():
                return None
        except Exception:
            logger.error("Daily budget check failed: stopping before the next request", exc_info=True)
            return _BudgetStop(_BUDGET_CHECK_FAILED_TEXT, _BUDGET_CHECK_FAILED_MARKER, check_failed=True)
        text = _BUDGET_REACHED_TEXT.format(limit=self._settings.daily_budget_usd)
        return _BudgetStop(text, _BUDGET_STOPPED_MARKER, check_failed=False)

    async def _ask_for_blank_reply(
        self, session: Session, response: LLMResponse, done: _TurnProgress, *, last_step: bool
    ) -> None:
        """Ask the model, once a turn, for the reply it left blank: the next step sends the prompt. It is kept
        in the session, since the next response's thinking is bound to the history it was made from; the blank
        response itself is not saved.

        Raises `LLMError` when there is no asking again: it was asked already, no step is left to send the
        prompt (``last_step``), or a call is ringing, which is reported at once. The turn's handler then says
        what the turn did, when it did something."""
        give_up = done.blank_retried or last_step or bool(done.call_sids)
        logger.warning(
            "The reply step completed with no text (model=%s stop_reason=%s output_tokens=%d); %s",
            response.model,
            response.stop_reason,
            response.output_tokens,
            "giving up" if give_up else "asking once more",
        )
        if give_up:
            raise LLMError("the reply step completed with no text")
        done.blank_retried = True
        await self._sessions.add_message(session, LLMMessage(role=MessageRole.USER, context=BLANK_REPLY_PROMPT))

    async def _record_cost(self, response: LLMResponse, session_id: str | None) -> float:
        """Record one completed request (see `record_response`) and return its cost."""
        return await record_response(self._costs, self._llm, response, self._settings.default_provider, session_id)

    async def _handle_message_stream(
        self,
        user_id: str,
        channel: str,
        text: str,
        images: list[tuple[bytes, str]] | None = None,
        channel_user_id: str | None = None,
        memory: bool = True,
        *,
        session: Session,
    ) -> AsyncGenerator[StreamChunk]:
        """
        Process a user message, yielding StreamChunks as the response is generated.

        Every step is one streamed request with the turn's tools and system prompt
        (issue #357): its text reaches the client as it is generated, its tool calls
        run, and the step without tool calls is the reply. Text a later step streams
        follows earlier text after a blank line. DONE carries everything streamed; the
        saved reply is the last step's text, since earlier text is saved with its calls.

        ``channel_user_id``, when given, is the channel-native ID and is
        passed to tool execution so channel-bound tools (``send_file``,
        ``send_image``) address the user's real channel ID instead of the
        cross-channel canonical ``user_id`` — see ``handle_message``, as is
        ``memory``.
        """
        self._last_active = (user_id, channel)
        # A refused turn is no turn: nothing is persisted, its user message included (PR #366 review)
        if not await self._turn_admitted():
            _log_turn(session.session_id, 0, TokenUsage(), 0.0)
            yield StreamChunk(
                StreamEventType.DONE,
                _BUDGET_REACHED_TEXT.format(limit=self._settings.daily_budget_usd),
                budget_reached=True,
            )
            return
        memory = self._memory_for_turn(session, memory)
        onboarding = (
            await self._onboarding_for_turn(session, user_id, channel, channel_name=None) if memory else _NO_ONBOARDING
        )

        img_contents, unreadable = await _image_contents(images)

        turn = await self._begin_turn(user_id, session_key=session.session_id)
        # Both are memory round trips: run them together (the language goes in the system prompt)
        context, language = await asyncio.gather(
            self._turn_context(user_id, text, memory=memory, user_timezone=turn.timezone),
            self._preferred_language(user_id, read=memory),
        )
        user_msg = LLMMessage(
            role=MessageRole.USER,
            content=text,
            images=img_contents,
            context=_with_unreadable_photos(context, unreadable),
        )
        await self._open_turn(session, user_msg)

        extra_system = ONBOARDING_FOLLOWUP_INSTRUCTION if onboarding.followup else None
        tool_schemas: list[dict[str, Any]] | None = None
        tool_plan: ToolPlan | None = None
        selects = False  # the turn's one answer to `_selection_applies`, given where the tools are selected
        if self._tools.has_tools:
            registry = self._tools.get_schemas()
            selects = self._selection_applies(registry)
            if selects:
                # Before the record is written: a message the loop's repair removes takes its record with it,
                # and the tools it surfaced would count as given (the loop repairs again, with nothing left to do)
                await self._repair_tool_pairs(session)
            tool_schemas = await self._turn_tools(session, registry, text, selects=selects)
            tool_plan = self._record_and_plan(registry, tool_schemas, user_msg, session.messages, selects)
        logger.debug(
            "Tools available (%d): %s",
            len(tool_schemas or []),
            [t.get("name") for t in (tool_schemas or [])],
        )

        async def build_prompt(tool_names: list[str], language: str | None) -> str:
            return await self._build_system_prompt(
                user_id, extra_system=extra_system, tool_names=tool_names, language=language
            )

        system_prompt = await build_prompt(_prompt_tools(tool_plan, tool_schemas), language)
        calendar_zones = CalendarReplyZones()
        consecutive_errors = 0
        circuit_broken = False
        recovery = _Recovery()
        response: LLMResponse | None = None
        total_cost = 0.0
        turn_usage = TokenUsage()
        turn_requests = 0

        full_text = ""  # everything the client received this turn
        reply = ""  # the reply: saved as the turn's final assistant message
        reply_response: LLMResponse | None = None  # the response `reply` came from, when it came whole
        step_text = ""  # what the current step streamed
        done = _TurnProgress()
        ending: str | None = None  # no request answers the turn's last tools
        budget_stop: _BudgetStop | None = None
        last_iteration = self._settings.max_tool_iterations - 1
        try:
            # One streamed request per step, each with the turn's tools and system prompt
            for iteration in range(self._settings.max_tool_iterations):
                # Checked again after every request, as on the non-stream path
                if turn_requests and (budget_stop := await self._budget_stop()) is not None:
                    break

                # Proactive sanitization: fix orphaned pairs before they reach the API
                if await self._repair_tool_pairs(session):
                    # A message it removed (a step's last result, say) took its record with it
                    _resurface_after_recovery(tool_plan, tool_schemas, user_msg, recovery.view(session))

                step_text = ""
                separator = _step_separator(full_text)
                step: LLMResponse | None = None
                try:
                    async for event in self._llm.stream_turn(
                        messages=recovery.view(session),
                        tools=tool_schemas,
                        system=system_prompt,
                        tool_plan=tool_plan,
                    ):
                        if event.response is not None:
                            step = event.response
                        elif event.text:
                            if separator and not step_text:
                                full_text += separator
                                yield StreamChunk(StreamEventType.TEXT, separator)
                            step_text += event.text
                            full_text += event.text
                            yield StreamChunk(StreamEventType.TEXT, event.text)
                except Exception as e:
                    if isinstance(e, LLMError) and not step_text:
                        outcome = await self._recover_from_rejected_history(session, e, recovery)
                        if outcome is _PairRecovery.RETRY:
                            _resurface_after_recovery(tool_plan, tool_schemas, user_msg, recovery.view(session))
                            continue
                        if _asks_for_resend(outcome, done.unfinished_text):
                            yield StreamChunk(StreamEventType.DONE, _SESSION_CLEARED_TEXT, cost_usd=total_cost)
                            return
                        if outcome is _PairRecovery.CLEARED:
                            # After a tool ran: straight to the reply that says so (see `_asks_for_resend`)
                            raise
                    logger.exception("Stream failed after %d chars", len(step_text))
                    if not step_text.strip():
                        raise
                    # The user already saw these chunks, so they are the reply
                    logger.warning("Keeping the %d streamed chars as the reply", len(step_text))
                    reply = step_text
                    break
                if step is None:
                    if not step_text.strip():
                        raise LLMError("stream_turn ended without a final response")
                    # The user already saw these chunks, so they are the reply
                    logger.warning("stream_turn ended without a final response; replying with the streamed text")
                    reply = step_text
                    break
                response = step
                recovery.settled(session)
                self._note_request(session, response, system_prompt, tool_schemas, tool_plan=tool_plan)
                total_cost += await self._record_cost(response, session.session_id)
                turn_usage += response.usage
                turn_requests += 1
                _refuse_truncated_output(response, self._settings.max_tokens)

                if not response.has_tool_calls:
                    if not step_text.strip():
                        await self._ask_for_blank_reply(session, response, done, last_step=iteration == last_iteration)
                        continue
                    reply = step_text
                    reply_response = response
                    break

                logger.info(
                    "LLM requested tools: %s",
                    [tc.name for tc in response.tool_calls],
                )
                assistant_msg = LLMMessage.from_response(response)
                # Cleared before the save: `add_message` holds the step's text in the session at once,
                # so a client gone while it writes must not have that text saved a second time
                step_text = ""
                await self._sessions.add_message(session, assistant_msg)

                iteration_had_error = False
                skills_loaded: list[str] = []
                found: list[str] = []  # tools find_tools reported this step
                for tool_call in response.tool_calls:
                    yield StreamChunk(StreamEventType.TOOL_START, f"Using {tool_call.name}...")
                    result = await self._execute_tool(
                        tool_call, user_id, channel, channel_user_id=channel_user_id, turn=turn
                    )
                    sid = done.record(tool_call, result)
                    result_msg = LLMMessage(
                        role=MessageRole.TOOL_RESULT,
                        content=result.content
                        if result.is_error
                        else calendar_zones.record(tool_call.name, result.content),
                        tool_call_id=result.tool_call_id,
                    )
                    await self._sessions.add_message(session, result_msg)
                    yield StreamChunk(StreamEventType.TOOL_DONE, tool_call.name, sid)
                    if result.is_error:
                        iteration_had_error = True
                    else:
                        _note_reselection(tool_call, result, skills_loaded, found)
                if skills_loaded or found:
                    reselected = await self._reselect_mid_turn(
                        _reselect_pool(tool_plan, self._tools),
                        text,
                        session.messages,
                        skills_loaded,
                        session,
                        selects=selects,
                        found=found,
                    )
                    tool_schemas, rebuild_prompt = _adopt_reselection(
                        reselected, tool_schemas, tool_plan, result_msg, session.messages
                    )
                    if rebuild_prompt:
                        # Read again: the turn may have changed it (set_preferred_language)
                        language = await self._preferred_language(user_id, read=memory)
                        system_prompt = await build_prompt(_schema_names(tool_schemas), language)

                if iteration_had_error:
                    consecutive_errors += 1
                    if consecutive_errors >= _MAX_CONSECUTIVE_ERRORS:
                        logger.warning("Circuit breaker: %d consecutive tool errors", consecutive_errors)
                        circuit_broken = True
                        break
                else:
                    consecutive_errors = 0
            else:
                ending = _MAX_ITERATIONS_TEXT
            if circuit_broken:
                ending = _TOOL_FAILURES_TEXT

            if ending is not None:
                # No request answers the last tools: the reply is the last step's text, already
                # streamed and saved with its tool calls, or a canned line sent and saved now (once:
                # the transcript shows what the client got)
                if response is not None and response.content.strip():
                    ending = response.content
                else:
                    if separator := _step_separator(full_text):
                        yield StreamChunk(StreamEventType.TEXT, separator)
                    full_text += separator + ending
                    yield StreamChunk(StreamEventType.TEXT, ending)
                    await self._sessions.add_message(session, LLMMessage(role=MessageRole.ASSISTANT, content=ending))
                if memory:
                    await self._store_exchange(user_id, channel, channel_user_id, text, ending)
                yield StreamChunk(StreamEventType.DONE, full_text, cost_usd=total_cost)
                return
        except (GeneratorExit, asyncio.CancelledError):
            # The client went away mid-turn (the web chat closes the stream): what the current step
            # streamed is in no saved message yet, so it is saved as the reply that was cut short.
            # Earlier steps' text went with their tool calls
            if step_text.strip():
                await self._save_interrupted(session, step_text)
            raise
        except Exception:
            unfinished = done.unfinished_text
            if unfinished is None:
                raise
            # As on the non-stream path: an error would hide what the turn did
            logger.exception("Streamed turn failed after its tools ran (placed calls: %s)", done.call_sids)
            # The client already received whatever was streamed, so the notice follows it
            tail = ("\n\n" if full_text.strip() else "") + unfinished
            full_text += tail
            yield StreamChunk(StreamEventType.TEXT, tail)
            # The failed step's text is in no saved message: it goes with the notice
            reply = step_text + ("\n\n" if step_text.strip() else "") + unfinished

        if budget_stop is not None:
            # A refusal, not a reply (PR #366 review): no streamed text, no onboarding question,
            # and only the marker saved; the client gets it as the turn's end, flagged
            await self._sessions.add_message(session, _budget_marker(budget_stop))
            # A reached budget still reads the answer; a failed check sends no further request
            if onboarding.ingest and not budget_stop.check_failed:
                await self._ingest_onboarding_reply(text, user_id, channel, onboarding)
            _log_turn(session.session_id, turn_requests, turn_usage, total_cost)
            yield StreamChunk(
                StreamEventType.DONE,
                budget_stop.text,
                cost_usd=total_cost,
                budget_reached=not budget_stop.check_failed,
                budget_check_failed=budget_stop.check_failed,
                turn_text=full_text,
            )
            return

        # ── Save the reply, with the warm question on a fresh session ──────
        # Saved and recorded before the client sees the question: a disconnect
        # while it streams still leaves the user asked. The reply only: text
        # streamed before a tool call is saved with that call.
        labelled = calendar_zones.apply(reply) if reply_response is not None else reply
        saved = await self._save_chat_reply(
            done,
            session,
            onboarding,
            user_id,
            channel,
            labelled,
            streamed=True,
            response=reply_response if labelled == reply else None,
        )
        if saved != reply:
            tail = saved[len(reply) :]
            full_text += tail
            yield StreamChunk(StreamEventType.TEXT, tail)

        # ── Onboarding: parse the user's reply and close the gate ─────────
        if onboarding.ingest:
            await self._ingest_onboarding_reply(text, user_id, channel, onboarding)

        # The exchange as a memory, as the blocking path stores it: most web turns stream
        if memory and saved:
            await self._store_exchange(user_id, channel, channel_user_id, text, saved)

        _log_turn(session.session_id, turn_requests, turn_usage, total_cost)
        yield StreamChunk(StreamEventType.DONE, full_text, cost_usd=total_cost)

    async def end_voice_session(self, session_key: str) -> None:
        """Drop a finished call's session from the cache (see ``stream_voice_turn``)."""
        self._voice_model_logged.discard(session_key)
        await self._sessions.evict(session_key)

    async def stream_voice_turn(
        self,
        user_id: str,
        channel: str,
        text: str,
        *,
        extra_system: str | None = None,
        channel_user_id: str | None = None,
        timings: dict[str, Any] | None = None,
        session_key: str | None = None,
    ) -> AsyncGenerator[StreamChunk]:
        from contextlib import aclosing

        session: Session | None = None
        try:
            async with (
                self._sessions.turn(user_id, channel, session_key) as session,
                aclosing(
                    self._stream_voice_turn(
                        user_id,
                        channel,
                        text,
                        extra_system=extra_system,
                        channel_user_id=channel_user_id,
                        timings=timings,
                        session_key=session_key,
                        session=session,
                    )
                ) as stream,
            ):
                with prompt_cache_session(lambda: _cache_key(session)):
                    async for chunk in stream:
                        yield chunk
        finally:
            # After the caller heard the reply, off the call's critical path
            if session is not None:
                self._schedule_compaction(session)

    async def _stream_voice_turn(
        self,
        user_id: str,
        channel: str,
        text: str,
        *,
        extra_system: str | None = None,
        channel_user_id: str | None = None,
        timings: dict[str, Any] | None = None,
        session_key: str | None = None,
        session: Session,
    ) -> AsyncGenerator[StreamChunk]:
        """One live phone-call turn, streamed (Sprint 5, T5.2).

        Differences from handle_message_stream, all latency- or call-driven:
        - single generation per iteration via ``stream_turn`` (text deltas AND
          tool calls from the same request — nothing is generated twice);
        - ``extra_system`` carries the per-turn voice context (call rules,
          language policy, phase instruction, appointment block);
        - tools filtered to the voice-compatible set (smaller schemas, no
          shell/file tools mid-call);
        - short outputs: ``voice_max_response_tokens`` (default 1024) and an
          optional fast ``voice_turn_model``;
        - no onboarding flow (nobody onboards mid-phone-call).

        ``session_key`` is the call's own session (the voice channel passes
        one per call). A session keyed by the other party's number would be
        shared by concurrent calls and replay earlier calls' turns; cross-call
        continuity is the thread context block's job (voice/threads.py).

        Yields TEXT deltas, TOOL_START/TOOL_DONE around tool execution, and a
        final DONE carrying the full turn text. LLM errors propagate so the
        voice channel's brain-error path (spoken retry/goodbye) applies.
        """
        import time

        from pincer.voice.voice_tools import filter_voice_tools

        turn_started = time.monotonic()
        self._last_active = (user_id, channel)
        turn = await self._begin_turn(user_id)
        # Each utterance carries its own memories and time, so the call's system
        # prompt stays the same while its extra_system does (Q15).
        context = await self._turn_context(user_id, text, memory=True, user_timezone=turn.timezone)
        user_msg = LLMMessage(role=MessageRole.USER, content=text, context=context)
        await self._open_turn(session, user_msg)
        # Growth within one turn is bounded by max_tool_iterations. Compaction runs after
        # the turn, off the call's critical path (see stream_voice_turn).

        # Sprint 11: in call context the bound gate owns the EXACT tool set
        # (tier table ∩ call scope); the Sprint-8 name filter is the fallback
        # when no gate is bound (legacy callers, tests).
        from pincer.voice.in_call_tools import current_gate

        call_gate = current_gate()
        if not self._tools.has_tools:
            tool_schemas = None
        elif call_gate is not None:
            tool_schemas = call_gate.filter_schemas(self._tools.get_schemas()) or None
        else:
            tool_schemas = filter_voice_tools(self._tools.get_schemas())
        # The hints and the MCP server block name only the tools this turn
        # sends (issue #300).
        system_prompt = await self._build_system_prompt(
            user_id,
            extra_system=extra_system,
            tool_names=_schema_names(tool_schemas),
        )
        max_tokens = int(getattr(self._settings, "voice_max_response_tokens", 1024) or 1024)
        # Thinking shares that budget. Read once per turn, so every request of
        # the turn (the silent retry too) sends the same values. An empty voice
        # setting passes None, which the provider reads as the global setting.
        reasoning_effort: ReasoningEffort | None = call_effort(self._settings.voice_reasoning_effort)
        thinking: ThinkingMode | None = call_thinking(self._settings.voice_thinking)

        # Voice turn model (Sprint 5 T5.4): "" = default provider+model;
        # "<model>" = default provider, that model; "openai:gpt-5-mini" = that
        # provider AND model — cross-provider tiering, chosen at runtime from
        # the dashboard (/api/voice/config) — which updates THIS settings
        # object, so its value is passed in. The default provider and model
        # are used when the override can't be built.
        turn_model = str(getattr(self._settings, "voice_turn_model", "") or "")
        voice_llm: BaseLLMProvider
        if isinstance(self._llm, LLMRouter):
            voice_llm, plan = self._llm.resolve_voice_turn(turn_model)
        else:
            # No router to build another provider: only the default provider can run.
            voice_llm = self._llm
            plan = plan_voice_turn(self._settings, turn_model, build=_no_router_build)
        voice_model = plan.model or None
        # What the silent retry may ask for: None for a model whose limit is not known
        model_limit = model_max_output_tokens(plan.effective_model)
        if session_key and session_key not in self._voice_model_logged:
            self._voice_model_logged.add(session_key)
            logger.info(
                "Voice call %s runs on provider %s / model %s", session_key, plan.provider, plan.effective_model
            )
        if timings is not None:
            # T5.1 stage split: everything before the LLM request (session I/O,
            # memory search, prompt assembly) vs. actual provider TTFT.
            timings["prep_ms"] = (time.monotonic() - turn_started) * 1000.0

        # Telephony telemetry. The turn tracer travels on a contextvar (bound by
        # the voice channel), so this stays a no-op for every non-voice caller
        # and the agent keeps no dependency on the voice subsystem's objects.
        from pincer.voice.telemetry.schema import EventName as _TelemetryEvent
        from pincer.voice.telemetry.schema import SpanName as _TelemetrySpan
        from pincer.voice.telemetry.schema import SpanStatus as _SpanStatus
        from pincer.voice.telemetry.tracer import current_turn_tracer

        turn_trace = current_turn_tracer()
        if turn_trace is not None:
            turn_trace.stamp(_TelemetryEvent.AGENT_PREP_DONE)

        full_text = ""
        ended_turn: LLMResponse | None = None  # the response that ended the turn with text
        consecutive_errors = 0
        recovery = _Recovery()
        repeats = _RepeatedCallGuard(call_gate) if call_gate is not None else None

        for _iteration in range(self._settings.max_tool_iterations):
            await self._repair_tool_pairs(session)

            # One tool iteration is one request, plus at most one silent retry
            # when that request is cut off before saying anything (Q8d). The
            # retry does not use up a tool iteration.
            request_max_tokens = max_tokens
            retried = False
            recover_pairs = False
            while True:
                response: LLMResponse | None = None
                request_text = ""  # what THIS request streamed, apart from the turn's full_text
                llm_span = (
                    turn_trace.open_span(
                        _TelemetrySpan.LLM,
                        attempt=_iteration + 1,
                        model=voice_model or "",
                        provider=getattr(voice_llm, "name", ""),
                        **({"retry": True, "max_tokens": request_max_tokens} if retried else {}),
                    )
                    if turn_trace is not None
                    else None
                )
                if turn_trace is not None:
                    turn_trace.stamp(_TelemetryEvent.LLM_REQUEST, model=voice_model or "", iteration=_iteration + 1)
                try:
                    async for event in voice_llm.stream_turn(
                        messages=recovery.view(session),
                        tools=tool_schemas,
                        system=system_prompt,
                        model=voice_model,
                        max_tokens=request_max_tokens,
                        reasoning_effort=reasoning_effort,
                        thinking=thinking,
                    ):
                        if event.response is not None:
                            response = event.response
                        elif event.text:
                            if turn_trace is not None:
                                turn_trace.stamp(_TelemetryEvent.LLM_FIRST_TOKEN)
                            full_text += event.text
                            request_text += event.text
                            yield StreamChunk(StreamEventType.TEXT, event.text)
                except LLMError as e:
                    if llm_span is not None:
                        llm_span.close(_SpanStatus.ERROR, error=type(e).__name__)
                    # CLEARED raises too: this utterance fails, but the cleared
                    # session lets the call's next one go through.
                    if await self._recover_from_rejected_history(session, e, recovery) is _PairRecovery.RETRY:
                        recover_pairs = True
                        break
                    raise
                if llm_span is not None:
                    cut_off = response is not None and response.truncated
                    llm_span.close(
                        _SpanStatus.ERROR if cut_off else "",
                        output_tokens=getattr(response, "output_tokens", 0) if response else 0,
                        model=getattr(response, "model", "") if response else "",
                        **({"error": "output_truncated"} if cut_off else {}),
                    )
                if response is None:  # provider stream ended without a final event
                    raise LLMError("stream_turn ended without a final response")
                recovery.settled(session)
                self._note_request(
                    session, response, system_prompt, tool_schemas, reasoning_effort=reasoning_effort, thinking=thinking
                )

                if timings is not None:
                    # Cache visibility: did the tools-prefix prompt cache hit?
                    timings.setdefault("cache_read_tokens", float(response.cache_read_tokens))
                    timings.setdefault(
                        "cache_write_tokens", float(response.cache_write_5m_tokens + response.cache_write_1h_tokens)
                    )
                    timings.setdefault("input_tokens", float(response.input_tokens))
                    # Which model actually served the turn (A/B attribution in the
                    # latency log — the runtime override can change mid-session).
                    if response.model:
                        timings.setdefault("turn_model", response.model)

                # A call in progress is never gated (Q11): this utterance ran, so it is recorded
                await self._record_cost(response, session.session_id)

                if not response.truncated:
                    break
                decision = decide_voice_truncation(
                    streamed_text=bool(request_text),
                    tool_calls=response.has_tool_calls,
                    max_tokens=request_max_tokens,
                    retried=retried,
                    model_limit=model_limit,
                )
                if decision.action is TruncationAction.RETRY and decision.max_tokens is not None:
                    # The cut-off response is dropped: nothing saved, no tool run,
                    # and the caller heard nothing from it.
                    if turn_trace is not None:
                        # call.retry records an ERROR-coded "llm_retry" event (always
                        # recorded, so the retry rate is measurable on every call) and
                        # bumps the call's retry_count. It feeds the llm_error count,
                        # which does not page.
                        turn_trace.call.retry(
                            "llm",
                            attempt=2,
                            max_tokens=decision.max_tokens,
                            output_tokens=response.output_tokens,
                        )
                    request_max_tokens = decision.max_tokens
                    retried = True
                    continue
                if decision.action is TruncationAction.RAISE:
                    # Logged once, without a traceback, by the voice channel.
                    raise LLMOutputTruncatedError(response.output_tokens, request_max_tokens)
                logger.warning(
                    "Voice turn [%s] cut off mid-sentence at max_tokens: %d of %d output tokens",
                    session_key or "-",
                    response.output_tokens,
                    request_max_tokens,
                )
                if turn_trace is not None:
                    turn_trace.stamp(
                        _TelemetryEvent.LLM_OUTPUT_TRUNCATED,
                        output_tokens=response.output_tokens,
                        max_tokens=request_max_tokens,
                    )
                break
            if recover_pairs:
                continue
            assert response is not None  # the request loop leaves with a response or raises

            if not response.has_tool_calls:
                ended_turn = None if response.truncated else response
                break

            assistant_msg = LLMMessage.from_response(response)
            await self._sessions.add_message(session, assistant_msg)

            iteration_had_error = False
            ran_new_call = False
            for tool_call in response.tool_calls:
                if repeats is not None and repeats.is_repeat(tool_call):
                    repeat = repeats.repeat_result(tool_call)
                    await self._sessions.add_message(
                        session,
                        LLMMessage(
                            role=MessageRole.TOOL_RESULT, content=repeat.content, tool_call_id=repeat.tool_call_id
                        ),
                    )
                    iteration_had_error = iteration_had_error or repeat.is_error
                    continue
                ran_new_call = True
                yield StreamChunk(StreamEventType.TOOL_START, tool_call.name)
                tool_span = (
                    turn_trace.open_span(
                        _TelemetrySpan.TOOL,
                        tool=tool_call.name,
                        iteration=_iteration + 1,
                        provider_request_id=getattr(tool_call, "id", "") or "",
                    )
                    if turn_trace is not None
                    else None
                )
                if turn_trace is not None:
                    # An EVENT per tool, not a turn stamp: a stamp records only
                    # the first occurrence, which would hide every tool after
                    # the first in a turn that called several.
                    turn_trace.call.event(
                        _TelemetryEvent.TOOL_START,
                        turn_id=turn_trace.turn.turn_id,
                        span_id=turn_trace.span_id,
                        tool=tool_call.name,
                        iteration=_iteration + 1,
                    )
                    turn_trace.bump("tool_calls")
                result = await self._execute_call_tool(
                    tool_call, user_id, channel, channel_user_id, call_gate, turn=turn
                )
                if repeats is not None:
                    repeats.record(tool_call, result)
                if tool_span is not None:
                    tool_span.close(_SpanStatus.ERROR if result.is_error else _SpanStatus.OK)
                if turn_trace is not None:
                    turn_trace.call.event(
                        _TelemetryEvent.TOOL_END,
                        turn_id=turn_trace.turn.turn_id,
                        span_id=turn_trace.span_id,
                        tool=tool_call.name,
                        error=bool(result.is_error),
                    )
                await self._sessions.add_message(
                    session,
                    LLMMessage(role=MessageRole.TOOL_RESULT, content=result.content, tool_call_id=result.tool_call_id),
                )
                yield StreamChunk(StreamEventType.TOOL_DONE, tool_call.name)
                if result.is_error:
                    iteration_had_error = True

            # A batch that also ran a new call goes back to the model, which
            # has not seen that result yet.
            if repeats is not None and repeats.exhausted and not ran_new_call:
                fallback = repeats.no_progress_line()
                if fallback:
                    spoken = f" {fallback}" if full_text and not full_text.endswith(" ") else fallback
                    full_text += spoken
                    yield StreamChunk(StreamEventType.TEXT, spoken)
                break

            if iteration_had_error:
                consecutive_errors += 1
                if consecutive_errors >= _MAX_CONSECUTIVE_ERRORS:
                    logger.warning("Voice turn circuit breaker: %d consecutive tool errors", consecutive_errors)
                    break
            else:
                consecutive_errors = 0

        if turn_trace is not None:
            turn_trace.stamp(_TelemetryEvent.LLM_DONE, characters=len(full_text))
        if full_text:
            # The turn's text, as spoken. Its model output is the last step's, when that ended the turn.
            await self._sessions.add_message(session, _reply_message(full_text, ended_turn))
        yield StreamChunk(StreamEventType.DONE, full_text)

    async def _select_tools(
        self,
        schemas: list[dict[str, Any]],
        text: str,
        history: list[LLMMessage] | None = None,
        *,
        query: str | None = None,
        kept: list[str] | None = None,
        found: Sequence[str] = (),
    ) -> list[dict[str, Any]]:
        """Trim a chat turn's tools to tool_selection_max via the tool selector (see tools/selection.py).

        ``history`` (the session's messages, or run_headless' own) supplies the
        recently called tools. Ranks on ``query`` when given, else on ``text``
        plus the assistant message it answers (see ``_selection_query``).
        ``found`` (what find_tools reported) is sent like recent tools, ahead of them.
        """
        if self.tool_selector is None or not schemas:
            return schemas
        called = [tc.name for msg in (history or [])[-_RECENT_TOOL_MESSAGES:] for tc in msg.tool_calls]
        recent = [*found, *reversed(called)]
        if query is None:
            query = _selection_query(text, history)
        if kept is None:
            return await self.tool_selector.select(schemas, query, recent)
        return await self.tool_selector.select(schemas, query, recent, kept=kept)

    def _selection_applies(self, schemas: list[dict[str, Any]]) -> bool:
        """Whether the selector trims these schemas, asked once per turn: whether the memory server can rank can
        change while the turn awaits its ranking, and the tools sent and the record of what was surfaced must agree."""
        return self.tool_selector is not None and self.tool_selector.applies(schemas)

    async def _turn_tools(
        self,
        session: Session,
        schemas: list[dict[str, Any]],
        text: str,
        *,
        query: str | None = None,
        selects: bool | None = None,
        found: Sequence[str] = (),
    ) -> list[dict[str, Any]]:
        """The tools a conversation's turn sends: with selection on, its kept list (session metadata)
        with this turn's new tools appended, so the tools sent before stay a cached prefix (#357, Q21).
        `selects` is the turn's own answer to `_selection_applies`, read again when not given."""
        if selects is None:
            selects = self._selection_applies(schemas)
        if not selects:
            return await self._select_tools(schemas, text, session.messages, query=query, found=found)
        kept = json.loads(session.metadata.get(TOOL_LIST_KEY, "[]"))
        selected = await self._select_tools(schemas, text, session.messages, query=query, kept=kept, found=found)
        session.metadata[TOOL_LIST_KEY] = json.dumps(_schema_names(selected))
        return selected

    def _record_and_plan(
        self,
        registry: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        carrier: LLMMessage,
        history: list[LLMMessage],
        selects: bool,
    ) -> ToolPlan | None:
        """Record the tools this turn picked on `carrier` (its user message), and say whether the turn declares
        its tools deferred: with a `ToolPlan` (the whole registry and the core set) when the provider takes
        them deferred (``defers_tools``) and some tool is declared normally (the core set is not empty), else None
        and the turn sends `tools`, its list, as before.

        Whenever the selector applies the record is written, on every wire, so a conversation that fails over
        keeps it (see `_unsurfaced`); a wire that does not defer ignores it. `history` is the messages the
        model has been given, `carrier` (a new message, with no record yet) among them. Nothing applies at or
        under the cap, or without a selector. `selects` is the turn's one answer to `_selection_applies`."""
        selector = self.tool_selector
        if selector is None or not selects:
            return None
        core = selector.core(registry)
        _record_surfaced(core, _schema_names(tools), carrier, history)
        if not core:
            # Every tool would be deferred, and the API wants one declared normally: the request is the
            # conversation's list, as on a wire that does not defer
            return None
        return ToolPlan(registry, frozenset(core)) if self._llm.defers_tools() else None

    async def _reselect_mid_turn(
        self,
        candidates: list[dict[str, Any]],
        text: str,
        history: list[LLMMessage],
        skills: list[str],
        session: Session | None = None,
        *,
        selects: bool,
        found: Sequence[str] = (),
    ) -> list[dict[str, Any]]:
        """Select a turn's tools again from ``candidates`` once skills loaded mid-turn (or find_tools reported
        ``found``, which are sent like recent tools), ranking on their text first.
        `selects` is the turn's own answer to `_selection_applies`, not asked again: a turn that started without
        selection (the memory server could not rank) keeps its tools whole when the server connects in the middle.

        A skill usually needs tools the user's message didn't rank (e.g. a
        google__ tool). Tools already called this turn stay, as recent tools.
        Callers rebuild the system prompt when the set changes, so its tool
        hints keep following the tools sent.
        """
        if not selects:
            return candidates
        query = "\n".join([*(s[:_SELECTION_EXTRA_CHARS] for s in skills), text])
        if session is not None:  # a conversation's: appended to its tool list
            return await self._turn_tools(session, candidates, text, query=query, selects=True, found=found)
        return await self._select_tools(candidates, text, history, query=query, found=found)

    async def _user_timezone(self, user_id: str) -> str:
        """This user's configured timezone, or "" to fall back to settings.

        Never raises and never blocks the turn: an identity DB that is missing,
        locked or simply has no timezone for this user just means the
        deployment-wide `PINCER_TIMEZONE` is used instead.
        """
        if not self.identity_resolver or not user_id:
            return ""
        try:
            return str(await self.identity_resolver.get_timezone(user_id) or "")
        except Exception:
            logger.debug("Timezone lookup failed for %s", user_id, exc_info=True)
            return ""

    async def _begin_turn(self, user_id: str, session_key: str = "", tool_pool: tuple[str, ...] | None = None) -> _Turn:
        """Mint this turn's ID and resolve the user's zone once for all its tool calls."""
        return _Turn(
            turn_id=new_id(),
            timezone=await self._user_timezone(user_id),
            session_key=session_key,
            tool_pool=tool_pool,
        )

    async def _build_system_prompt(
        self,
        user_id: str,
        *,
        extra_system: str | None = None,
        tool_names: Collection[str] | None = None,
        language: str | None = None,
    ) -> str:
        """Build the system prompt: only parts that stay the same for a whole
        conversation until one of them changes (issue #357, Q14). Recalled
        memories and the current time change every turn, so they travel on the
        user message instead (``_turn_context``).

        ``tool_names`` are the tools sent with this turn (the tool hints and
        the MCP server block follow them); ``None`` means the whole registry.
        ``language`` is the user's stored language, read by the caller
        (``_preferred_language``) alongside the turn's memory search; None
        leaves it out. Nothing here reads memory.
        """
        base_prompt = self._settings.system_prompt + "\n\n" + PROFILE_USAGE_INSTRUCTION
        offered = None if tool_names is None else set(tool_names)
        if tool_names is None:
            tool_names = self._tools.list_tools()

        # Phone-call guidance when make_phone_call tool is available
        if _CALL_TOOL in tool_names:
            base_prompt += (
                "\n\nWhen the user asks you to call a phone number, you MUST use the "
                "make_phone_call tool. Do not describe or simulate the call in your response — call the tool."
            )
            lookups = [f"{name} ({source})" for name, source in _NUMBER_LOOKUP_TOOLS if name in tool_names]
            if lookups:
                base_prompt += (
                    " make_phone_call needs a phone number: when the user names a person instead of a number,"
                    f" look the number up first with {', then '.join(lookups)}, then call."
                    " If no lookup finds a number, ask the user for it."
                )

        if LANGUAGE_TOOL_NAME in tool_names:
            base_prompt += "\n\n" + LANGUAGE_TOOL_HINT

        if FIND_TOOLS in tool_names:
            base_prompt += "\n\n" + FIND_TOOLS_HINT

        # Google Workspace tool chain hints when the tools they name are sent
        if _GOOGLE_HINT_TOOLS.intersection(tool_names):
            base_prompt += "\n" + _GOOGLE_TOOL_CHAIN_HINTS

        # Inject available skills (progressive disclosure level 1)
        if self.skill_service:
            # Picks up a rebuild announced by another process (one local file read otherwise).
            skill_index = await asyncio.to_thread(self.skill_service.ensure_current)
            skills_block = skill_index.render_prompt_block(max_tokens=self._settings.skills_max_prompt_tokens)
            if skills_block:
                base_prompt += (
                    "\n\n[Available Skills — call load_skill(name) to read one before using its scripts]\n"
                    + skills_block
                )

        # Inject connected MCP server info when available
        if self.mcp_manager:
            try:
                servers = await self.mcp_manager.list_servers()
                connected = [s for s in servers if s["connected"]]
                if offered is not None:
                    # Only the tools this turn sends are advertised: a server
                    # with none of them is left out, and one with some of them
                    # shows that count and none of its instructions, which
                    # describe the tools the model was not given too.
                    shown = []
                    for s in connected:
                        registered = set(self.mcp_manager.tool_names(s["name"]))
                        sent = len(offered & registered)
                        if sent:
                            partial = sent < len(registered)
                            shown.append(
                                {**s, "tool_count": sent, "instructions": None if partial else s.get("instructions")}
                            )
                    connected = shown
                if connected:
                    max_chars = self._settings.mcp_instructions_max_chars
                    server_lines = []
                    for s in connected:
                        server_lines.append(f"  - {s['name']} ({s['tool_count']} tool(s))")
                        instructions = s.get("instructions")
                        if instructions:
                            collapsed = " ".join(instructions.split())
                            if max_chars and len(collapsed) > max_chars:
                                collapsed = collapsed[:max_chars] + "…"
                            server_lines.append(f"    → {collapsed}")
                    base_prompt += "\n\n[Connected MCP servers — use their prefixed tools when relevant]\n" + "\n".join(
                        server_lines
                    )
                self._mcp_list_outage.clear()
            except Exception:
                self._mcp_list_outage.log("Failed to fetch MCP server list for prompt", exc_info=True)

        if language:
            base_prompt += f"\n\n[User preferred language: {language}]\n{PREFERRED_LANGUAGE_NOTE}"
        if extra_system:
            base_prompt += "\n\n" + extra_system
        return base_prompt

    async def _preferred_language(self, user_id: str, *, read: bool) -> str | None:
        """The user's stored language for the system prompt, or None.

        ``read`` False skips it: a memory-free turn reads nothing from memory,
        a voice call speaks the one language pinned on the call (its
        LANGUAGE_POLICY), and an outbound call's other party is not the user.
        Read directly, not through the memory search: a message that shares no
        word with the profile must still get its language. A failed read costs
        only the language.
        """
        if not (read and self._memory):
            return None
        try:
            language = await get_preferred_language(self._memory, user_id)
        except Exception:
            self._language_outage.log("Failed to read the preferred language for prompt", exc_info=True)
            return None
        self._language_outage.clear()
        return language

    async def _turn_context(self, user_id: str, text: str, *, memory: bool, user_timezone: str) -> str:
        """The context sent with the user's message: memories recalled for
        ``text`` (with ``memory``), then the current time.

        Computed once per turn and kept on the message, so every later request
        replays it unchanged and the system prompt stays identical (Q15). The
        model has no clock and will invent today's date if nothing states it
        (see core/clock.py). A failed search costs only the memories.
        """
        parts: list[str] = []
        if self._memory and memory:
            try:
                memories = await self._memory.search_text(text, user_id=user_id, limit=3)
                block = "\n".join(f"- {m.content}" for m in memories)
            except Exception:
                # Inside the handler, so the outage warning carries the traceback.
                self._memory_outage.log("Failed to fetch memories for prompt", exc_info=True)
            else:
                self._memory_outage.clear()
                if block:
                    parts.append(f"{MEMORY_BLOCK_HEADER}\n{block}")
        parts.append(current_time_block(self._settings, user_timezone))
        return "\n\n".join(parts)

    @staticmethod
    def _memory_for_turn(session: Session, memory: bool) -> bool:
        """Whether the turn uses long-term memory; a turn without it marks the
        session memory-free, and every later turn in it follows (see
        ``handle_message``'s ``memory``)."""
        memory = memory and not session.is_memory_free()
        if not memory:
            session.mark_memory_free()
        return memory

    async def _onboarding_for_turn(
        self,
        session: Session,
        user_id: str,
        channel: str,
        *,
        channel_name: str | None,
    ) -> _Onboarding:
        """Decide this turn's onboarding, before its user message is appended.

        The state is kept per user and channel (``SessionManager.onboarding``),
        whichever session the turn runs in: a web chat conversation asks a
        brand-new user, and once asked, the user's next message in any session
        is read for an answer. Channels that split sessions through
        ``channel`` itself (Slack and Teams threads) are onboarded per thread.

        A user with no row yet is read from the flags their session carried
        before the table existed, so nobody onboarded then is asked again. That
        first read also writes a completed row for a user who will never be
        asked (onboarded before the table, or with history older than any turn,
        see `_should_close_existing`), so their later turns hit the completed
        cache and read nothing.

        Once `_ONBOARDING_ANSWER_WINDOW_S` has passed since the question, the
        next message is still read: an answer completes onboarding, and
        anything else closes the gate as expired (``last_chance``). A late
        answer is never dropped unread. Failed late reads are bounded too:
        see `_ingest_onboarding_reply`.

        Voice is never onboarded: nobody onboards mid-phone-call, and with a
        session per call every call's first turn would look like a new user.
        """
        if (channel_name or channel) == "voice":
            return _NO_ONBOARDING
        onboarding = self._sessions.onboarding
        if onboarding.is_completed_cached(user_id, channel):
            return _NO_ONBOARDING
        record = await onboarding.get(user_id, channel)
        if record is not None:
            if record.completed_at is not None:
                return _NO_ONBOARDING
            if record.asked_at is not None and time.time() - record.asked_at > _ONBOARDING_ANSWER_WINDOW_S:
                return _reading_onboarding(session, last_chance=True)
            return _reading_onboarding(session)
        if session.is_onboarded():
            await self._close_known_onboarding(user_id, channel, "legacy")
            return _NO_ONBOARDING
        if session.onboarding_prompt_already_sent():
            return _reading_onboarding(session)
        # New: nothing stored for this user on the channel, in any session.
        new = session.is_fresh() and not await self._sessions.has_stored_sessions(user_id, channel)
        if not new and await self._should_close_existing(user_id, channel):
            await self._close_known_onboarding(user_id, channel, "existing")
        return _Onboarding(prompt=new, ingest=False)

    async def _should_close_existing(self, user_id: str, channel: str) -> bool:
        """True when a user who is not new may be closed as ``existing``: they
        have a stored session on the channel created more than the answer
        window (24 h) ago.

        Stored history alone is not enough. A brand-new user's first turn
        saves its user message, then runs the model for seconds before it
        asks; another turn for them (another conversation, maybe another
        process) sees that history meanwhile, and closing the gate then would
        make the asking turn's `claim_prompt` lose, so its question would show
        but its answer go unread. No turn lasts the answer window, so history
        older than that was never written by a turn still asking. A user whose
        history is all newer keeps one read per turn until it is older.
        """
        cutoff = datetime.now(UTC) - timedelta(seconds=_ONBOARDING_ANSWER_WINDOW_S)
        return await self._sessions.has_stored_sessions(user_id, channel, created_before=cutoff)

    async def _close_known_onboarding(self, user_id: str, channel: str, reason: Literal["legacy", "existing"]) -> None:
        """Write a completed row for a user who will never be asked, so later
        turns skip the read. Only an optimisation: a failed write is logged
        (once per outage) and the turn goes on."""
        try:
            closed = await self._sessions.onboarding.complete_known(user_id, channel, now=time.time(), reason=reason)
        except Exception:
            self._close_known_outage.log(
                "onboarding.close_known_failed user=%s channel=%s reason=%s",
                user_id,
                channel,
                reason,
                exc_info=True,
            )
            return
        self._close_known_outage.clear()
        if closed:
            logger.info("onboarding.closed_known user=%s channel=%s reason=%s", user_id, channel, reason)

    async def _reserve_onboarding_prompt(self, onboarding: _Onboarding, user_id: str, channel: str) -> bool:
        """Hold the right to ask, before the question is appended.

        True when the caller should append it. False while another turn for
        the user and channel holds it, or once one has recorded it: two first
        messages at once ask only once. The caller releases it in a `finally`.
        """
        key = (user_id, channel)
        if not onboarding.prompt or key in self._onboarding_reserved:
            return False
        self._onboarding_reserved.add(key)
        try:
            claimed = await self._sessions.onboarding.get(user_id, channel) is not None
        except BaseException:
            self._onboarding_reserved.discard(key)
            raise
        if claimed:
            self._onboarding_reserved.discard(key)
        return not claimed

    async def _save_reply(
        self,
        session: Session,
        onboarding: _Onboarding,
        user_id: str,
        channel: str,
        text: str,
        *,
        streamed: bool,
        response: LLMResponse | None = None,
    ) -> str:
        """Save the turn's reply, with the onboarding question appended when
        this turn asks it, and return the saved text. A streamed turn sends
        the part after `text` only once this returns.

        ``response`` is the model response `text` came from: the saved message keeps its output
        verbatim (thinking included) unless the onboarding question changed the text.

        The question is claimed before the save, and the claim undone if the
        save fails, so a recorded question is one the history holds. A turn
        that loses the claim to another process leaves the question out.
        """
        if not text:
            return text
        if not await self._reserve_onboarding_prompt(onboarding, user_id, channel):
            await self._sessions.add_message(session, _reply_message(text, response))
            return text
        claimed: bool | None = None  # None: claim_prompt raised, and its insert may have committed
        try:
            try:
                claimed = await self._sessions.onboarding.claim_prompt(
                    user_id, channel, session.session_id, now=time.time()
                )
                if claimed:
                    text = _with_onboarding_question(text, streamed=streamed)
                    response = None  # the saved text is no longer the model's output
                await self._sessions.add_message(session, _reply_message(text, response))
            except BaseException:
                if claimed is not False:
                    await self._release_onboarding_prompt(session, user_id, channel)
                raise
        finally:
            self._onboarding_reserved.discard((user_id, channel))
        if claimed:
            logger.info("onboarding.prompt_sent user=%s channel=%s", user_id, channel)
        else:
            logger.info("onboarding.prompt_already_recorded user=%s channel=%s", user_id, channel)
        return text

    async def _save_chat_reply(
        self,
        done: _TurnProgress,
        session: Session,
        onboarding: _Onboarding,
        user_id: str,
        channel: str,
        text: str,
        *,
        streamed: bool,
        response: LLMResponse | None = None,
    ) -> str:
        """`_save_reply` for a chat turn: when the save fails after a tool did something, the reply is sent
        unsaved, since an error would ask the user to do it again."""
        try:
            return await self._save_reply(
                session, onboarding, user_id, channel, text, streamed=streamed, response=response
            )
        except Exception:
            if done.unfinished_text is None:
                raise
            logger.exception("Could not save the reply of a turn whose tools ran; sending it unsaved")
            return text

    async def _release_onboarding_prompt(self, session: Session, user_id: str, channel: str) -> None:
        """Best-effort undo of this turn's claim after its reply failed to save.
        If it fails too, the next message is read for an answer to a question
        the user never saw; the empty-reply count and expiry close that."""
        try:
            if await self._sessions.onboarding.release_prompt(user_id, channel, session.session_id):
                logger.info("onboarding.prompt_released user=%s channel=%s", user_id, channel)
        except Exception:
            logger.warning("onboarding.prompt_release_failed user=%s channel=%s", user_id, channel, exc_info=True)

    async def _ingest_onboarding_reply(
        self,
        reply_text: str,
        user_id: str,
        channel: str,
        onboarding: _Onboarding,
    ) -> None:
        """Ask the model whether the message answers the onboarding question,
        and read name / use_case / language from it.

        An answer with a field in it closes the gate, and the turn that closes
        it writes the profile. A message the model says is no answer (a task),
        or one with no field, is only counted: the gate closes, empty, at
        `_ONBOARDING_MAX_EMPTY_REPLIES`, and its text is never kept. On the
        `last_chance` read, after the answer window, such a message closes the
        gate as expired instead.

        A failed extraction call is not a reply at all. Within the window it
        leaves the gate as it was, but a run of them pauses reading
        (`_ONBOARDING_FAILED_READS`), so an outage does not delay every turn.
        One read is then tried, and its failure pauses again. Turns already
        past the check when the pause starts still finish their calls.

        A message sent during a pause is not read later, and the reply does not
        say so: only the extraction could tell an answer from a task, so the
        notice would go out on every message. The first message after the
        question is never paused, and the conversation and its exchange memory
        keep an unread answer.

        A turn cancelled during the call (a web client that went away) says
        nothing about the provider, unless it had already waited
        `_ONBOARDING_SLOW_READ_S`: a client giving up on a call stuck in
        retries must count, or an outage would never pause reading for it.
        That is for the pause only. After the window a counted failure closes
        the gate for good, so a cancelled read never counts there.

        After the window nothing is paused: the failure is counted in
        `attempts` with the empty replies, and the gate closes as expired at
        `_ONBOARDING_MAX_EMPTY_REPLIES`: a failing extractor costs a user a
        bounded number of extra calls, and a transient outage still drops no
        answer while the next message is read again.

        The extraction belongs to its turn and is not budget-checked again: a
        turn admitted under the daily budget reads its message even when its own
        requests crossed the limit, as a call in progress is never cut. A turn
        the budget refused never gets here (PR #366 review).
        """
        name: str | None = None
        use_case: str | None = None
        language: str | None = None

        reads = self._sessions.onboarding
        started = time.monotonic()
        if not onboarding.last_chance and not reads.begin_read(
            user_id, channel, now=started, rule=_ONBOARDING_FAILED_READS
        ):
            logger.debug("onboarding.read_paused user=%s channel=%s", user_id, channel)
            return

        try:
            extraction_msg = LLMMessage(
                role=MessageRole.USER,
                content=EXTRACTION_PROMPT_TEMPLATE.format(reply=reply_text[:2000]),
            )
            response = await self._llm.complete(
                messages=[extraction_msg],
                max_tokens=_ONBOARDING_EXTRACTION_MAX_TOKENS,
                temperature=0,
                reasoning_effort=STRUCTURED_CALL_EFFORT,
                thinking=STRUCTURED_CALL_THINKING,
                pinned=True,
            )
        except asyncio.CancelledError:
            if not onboarding.last_chance:
                now = time.monotonic()
                if now - started >= _ONBOARDING_SLOW_READ_S:
                    paused = reads.fail_read(user_id, channel, started=started, now=now, rule=_ONBOARDING_FAILED_READS)
                    logger.warning(
                        "Onboarding extraction cancelled after %.0fs; paused=%s user=%s channel=%s",
                        now - started,
                        paused,
                        user_id,
                        channel,
                    )
                else:
                    reads.abandon_read(user_id, channel, started=started)
            raise
        except Exception as e:
            if onboarding.last_chance:
                closed = await self._sessions.onboarding.record_failed_late_read(
                    user_id, channel, max_reads=_ONBOARDING_MAX_EMPTY_REPLIES, now=time.time()
                )
                logger.warning(
                    "Onboarding extraction failed after the answer window; closed=%s user=%s channel=%s: %s",
                    closed,
                    user_id,
                    channel,
                    e,
                )
                return
            paused = reads.fail_read(
                user_id, channel, started=started, now=time.monotonic(), rule=_ONBOARDING_FAILED_READS
            )
            logger.warning(
                "Onboarding extraction failed; the gate is left open: paused=%s user=%s channel=%s: %s",
                paused,
                user_id,
                channel,
                e,
            )
            return
        reads.pass_read(user_id, channel, started=started)
        await self._record_cost(response, None)
        data = _safe_json_loads(response.content or "")
        if isinstance(data, dict) and data.get("answers_question") is True:
            name = _clean_profile_value(data.get("name"))
            use_case = _clean_profile_value(data.get("use_case"))
            language = _clean_profile_value(data.get("language"))

        if not any([name, use_case, language]):
            await self._close_onboarding_unanswered(user_id, channel, last_chance=onboarding.last_chance)
            return

        if not await self._sessions.onboarding.complete_answer(user_id, channel, now=time.time()):
            # Another answer closed the gate first.
            logger.info("onboarding.already_completed user=%s channel=%s", user_id, channel)
            return
        logger.info(
            "onboarding.completed user=%s channel=%s fields=%s",
            user_id,
            channel,
            [k for k, v in (("name", name), ("use_case", use_case), ("language", language)) if v],
        )

        if self._memory:
            try:
                await self._memory.add_profile(
                    user_id=user_id,
                    name=name,
                    use_case=use_case,
                    language=language,
                )
            except Exception:
                logger.debug("Failed to write profile memory", exc_info=True)

    async def _close_onboarding_unanswered(self, user_id: str, channel: str, *, last_chance: bool) -> None:
        """A read found no answer: after the answer window the gate closes as
        expired, and before it the reply is counted as empty."""
        onboarding = self._sessions.onboarding
        if last_chance:
            if await onboarding.complete(user_id, channel, now=time.time()):
                logger.info("onboarding.expired user=%s channel=%s", user_id, channel)
            else:
                logger.info("onboarding.already_completed user=%s channel=%s", user_id, channel)
            return
        closed = await onboarding.record_empty_reply(
            user_id, channel, max_empty=_ONBOARDING_MAX_EMPTY_REPLIES, now=time.time()
        )
        logger.info("onboarding.empty_reply user=%s channel=%s closed=%s", user_id, channel, closed)

    async def _execute_tool(
        self,
        tool_call: ToolCall,
        user_id: str,
        channel: str,
        channel_name: str | None = None,
        channel_user_id: str | None = None,
        *,
        skip_approval: bool = False,
        turn: _Turn | None = None,
    ) -> ToolResult:
        """Execute one tool call, logging a "Tool call" and a matching "Tool
        result" line (tool, turn, call, error flag, duration) for every tool.

        ``turn`` carries the turn ID and the user's zone; a caller outside a
        turn (tests, one-off paths) gets a fresh one for this call.
        """
        turn = turn or await self._begin_turn(user_id)
        return await self._traced(
            tool_call,
            turn,
            lambda: self._run_tool_call(
                tool_call, user_id, channel, channel_name, channel_user_id, skip_approval=skip_approval, turn=turn
            ),
        )

    async def _traced(self, tool_call: ToolCall, turn: _Turn, run: Callable[[], Awaitable[ToolResult]]) -> ToolResult:
        """One "Tool call" and one matching "Tool result" log line around ``run``."""
        logger.info(
            "Tool call: %s(%s) [turn=%s call=%s]", tool_call.name, tool_call.arguments, turn.turn_id, tool_call.id
        )
        started = time.monotonic()
        result: ToolResult | None = None
        try:
            result = await run()
            return result
        finally:
            logger.info(
                "Tool result: tool=%s turn=%s call=%s error=%s duration_ms=%d",
                tool_call.name,
                turn.turn_id,
                tool_call.id,
                result.is_error if result is not None else True,
                (time.monotonic() - started) * 1000,
            )

    async def _run_tool_call(
        self,
        tool_call: ToolCall,
        user_id: str,
        channel: str,
        channel_name: str | None,
        channel_user_id: str | None,
        *,
        skip_approval: bool,
        turn: _Turn,
    ) -> ToolResult:
        """Execute a single tool call, catching errors.

        ``channel_user_id``, when given, is the channel-native ID (e.g. a
        Telegram numeric ID or WhatsApp JID) and takes priority over the
        canonical ``user_id`` for the tool-execution context — channel-bound
        tools like ``send_file``/``send_image`` need the native ID to actually
        address the user, not the cross-channel canonical identity.

        If the tool requires approval and a callback is configured, the user
        is prompted first.  Without a callback the tool still runs (backward
        compat with shell_require_approval) but a warning is logged.

        ``skip_approval``, when True, bypasses the approval gate entirely
        regardless of ``require_approval``/``approval_required`` config.
        Only ``run_headless`` (proactive/scheduled execution, no live user
        to approve anything) and the Sprint 11 in-call gate (which IS the
        approval authority during a phone call) may set this — never the
        plain ``handle_message``/``handle_message_stream`` paths.
        """
        # Guard: block Google-related code in general-purpose execution tools
        if tool_call.name in ("python_exec", "shell_exec"):
            code = tool_call.arguments.get("code", "") or tool_call.arguments.get("command", "")
            if any(p in code.lower() for p in _GOOGLE_FALLBACK_PATTERNS):
                return ToolResult(
                    tool_call_id=tool_call.id,
                    content=json.dumps(
                        {
                            "error": (
                                "Do not use python_exec/shell_exec for Google Workspace operations. "
                                "The sandbox has no Google credentials or libraries (no gspread, no openpyxl). "
                                "Use the native google__* tools instead. "
                                "For Gmail attachments: google__search_messages"
                                " → google__get_message → google__get_attachment. "
                                "For Drive regular files: google__download_file(file_id=...). "
                                "For Drive Google Docs/Sheets/Slides: "
                                "google__export_google_doc(file_id=..., export_format='pdf'). "
                                "For Drive uploads: google__upload_file(file_path=...). "
                                "If you don't know the file path, call google__list_local_files() first. "
                                "For Sheets: google__get_sheet_values("
                                "spreadsheet_id=..., sheet_name=..., columns=...). "
                                "For Sheets search: google__search_sheet_values("
                                "spreadsheet_id=..., search_value=...). "
                                "Get spreadsheet_id via google__search_drive_files("
                                "name='<name>', file_type='spreadsheet')."
                            )
                        }
                    ),
                    is_error=True,
                )

        if not skip_approval and self._tools.requires_approval(tool_call.name, tool_call.arguments):
            if self._approval_callback:
                try:
                    outcome = as_outcome(
                        await self._approval_callback(
                            tool_call.name,
                            await self._tools.approval_display_args(tool_call.name, tool_call.arguments),
                            user_id,
                            channel_name or channel,
                        )
                    )
                except Exception:
                    logger.exception("Approval callback failed for '%s'", tool_call.name)
                    outcome = ApprovalOutcome.UNAVAILABLE
                if outcome is not ApprovalOutcome.APPROVED:
                    # The callback has already logged why (timeout, missing stream, ...).
                    return ToolResult(
                        tool_call_id=tool_call.id,
                        content=approval_tool_message(tool_call.name, outcome),
                        is_error=True,
                    )
            else:
                logger.warning(
                    "Tool '%s' requires approval but no callback is configured; auto-approving.",
                    tool_call.name,
                )

        await self._fire_tool_event("start", tool_call, user_id, channel)
        try:
            try:
                result_text = await self._tools.execute(
                    tool_call.name,
                    tool_call.arguments,
                    context={
                        "user_id": channel_user_id or user_id,
                        "channel": channel,
                        "pincer_user_id": user_id,
                        "channel_name": channel_name or channel,
                        # Per-user identity zone: calendar tools read
                        # offset-less times in it when the calendar's own
                        # zone is unavailable ("" = use PINCER_TIMEZONE).
                        "timezone": turn.timezone,
                        # On a call: the voice zone the calendar tools work in.
                        **({CALL_TIMEZONE_KEY: turn.call_timezone} if turn.call_timezone else {}),
                        # Tracing (log lines) and calendar create dedup.
                        "turn_id": turn.turn_id,
                        "tool_call_id": tool_call.id,
                        # The chat session a placed call reports back into.
                        **({"session_key": turn.session_key} if turn.session_key else {}),
                        # What find_tools may report: only tools this turn can send
                        **({FIND_TOOLS_POOL_KEY: turn.tool_pool} if turn.tool_pool is not None else {}),
                    },
                )
                if tool_call.name == _CALL_TOOL:
                    logger.info(
                        "make_phone_call result: %s",
                        (result_text[:200] + "..." if len(result_text) > 200 else result_text)
                        if result_text
                        else "(empty)",
                    )
                return ToolResult(
                    tool_call_id=tool_call.id,
                    content=result_text,
                    is_error=False,
                )
            except ToolNotFoundError:
                return ToolResult(
                    tool_call_id=tool_call.id,
                    content=f"Error: Tool '{tool_call.name}' not found.",
                    is_error=True,
                )
            except SandboxDenied as e:
                logger.warning("Tool '%s' denied: %s", tool_call.name, e)
                return ToolResult(
                    tool_call_id=tool_call.id,
                    content=f"Error executing {tool_call.name}: {e}",
                    is_error=True,
                )
            except ToolReportedError as e:
                # An expected failure the tool reported, not a crash: no traceback.
                logger.warning("Tool '%s' reported an error: %s", tool_call.name, e.log_message)
                return ToolResult(
                    tool_call_id=tool_call.id,
                    content=f"Error executing {tool_call.name}: {e}",
                    is_error=True,
                )
            except Exception as e:
                logger.exception("Tool '%s' failed", tool_call.name)
                return ToolResult(
                    tool_call_id=tool_call.id,
                    content=f"Error executing {tool_call.name}: {type(e).__name__}: {e}",
                    is_error=True,
                )
        finally:
            await self._fire_tool_event("end", tool_call, user_id, channel)

    async def _execute_call_tool(
        self,
        tool_call: ToolCall,
        user_id: str,
        channel: str,
        channel_user_id: str | None,
        call_gate: Any,
        *,
        channel_name: str | None = None,
        turn: _Turn | None = None,
    ) -> ToolResult:
        """Sprint 11: run one tool_use through the in-call gate.

        The gate is the approval authority in call context (tiers, verbal /
        user / off modes, write budget, timeouts) — so the registry's generic
        approval prompt is skipped; without a gate the normal path applies.
        """
        # Times on a call are in the voice zone (as the call prompt says): the calendar
        # tools read and show times in it, gated or not.
        call_turn = replace(
            turn or await self._begin_turn(user_id), call_timezone=get_voice_timezone(self._settings).key
        )
        if call_gate is None:
            # Reached from _stream_voice_turn, which passes current_gate() as is: a voice turn
            # with no gate bound (no tracked call, or one already ended) still reads the voice zone.
            return await self._execute_tool(tool_call, user_id, channel, channel_name, channel_user_id, turn=call_turn)

        async def _run() -> tuple[str, bool]:
            # Untraced here: the pair around the gate below covers the call,
            # including tools the gate denies or times out without running.
            inner = await self._run_tool_call(
                tool_call, user_id, channel, channel_name, channel_user_id, skip_approval=True, turn=call_turn
            )
            return inner.content, inner.is_error

        async def _gated() -> ToolResult:
            # The model's arguments: an idempotency key in them is never trusted.
            gate_result = await call_gate.run(tool_call.name, tool_call.arguments, _run, trusted_key=False)
            return ToolResult(tool_call_id=tool_call.id, content=gate_result.content, is_error=gate_result.is_error)

        return await self._traced(tool_call, call_turn, _gated)

    async def _fire_tool_event(
        self,
        phase: str,
        tool_call: ToolCall,
        user_id: str,
        channel: str,
    ) -> None:
        if not self._tool_event_callback:
            return
        try:
            await self._tool_event_callback(
                phase,
                tool_call.name,
                tool_call.arguments,
                user_id,
                channel,
            )
        except Exception:
            logger.debug("tool_event_callback failed", exc_info=True)
