"""Whether a tool call did something, read from its result.

Many tools report a refusal or a failure as an ordinary result, for the model to read, so
``ToolResult.is_error`` alone does not tell whether a call changed anything. A failure does not always mean
that nothing happened either: a request that timed out may have gone through.
"""

from __future__ import annotations

import json
import re

from pincer.integrations.google.calendar_conflicts import CONFLICT_MARKER
from pincer.mcp.calendar_alias import NOT_CONNECTED

#: Tools that run code of the model's choosing: an "Error" in their output may follow work already done
_RUNS_CODE = frozenset({"shell_exec", "python_exec", "run_skill_script"})
#: How the result of a refused or failed call starts. `CONFLICT_MARKER` is the calendar overlap refusal,
#: Google's and Microsoft 365's; "is not configured" is `ToolRegistry.execute` answering for a tool without its
#: settings; the bracketed ones are the MCP bridge's and exporter's
_FAILED = re.compile(
    rf"\s*(?:Error\b|{re.escape(CONFLICT_MARKER)}|{re.escape(NOT_CONNECTED)}|\S+ is not configured: missing "
    r"|(?:Failed to|Could not|Cannot|Invalid|Refusing to) |Permission denied\b|(?:The )?Members API "
    r"|Email NOT sent\b|⛔ Email BLOCKED\b|\[(?:RateLimited|Denied|Not approved|Error)\])"
)
#: How the agent reports a call that raised, as opposed to one it never ran (not approved, say)
_RAISED = "Error executing "
_UNCERTAIN = re.compile(r"timed? ?out|may or may not", re.IGNORECASE)


def did_something(tool_name: str, content: str, *, is_error: bool) -> bool:
    """False when the result reads as a refusal or a failure. When it is not certain that nothing happened (a
    timeout, a failure without a reason, output of code that ran) the answer is True: a needless "check the
    result" costs less than doing a thing twice."""
    if is_error:
        return content.startswith(_RAISED) and _is_uncertain(content)
    if tool_name in _RUNS_CODE:
        return True
    if _FAILED.match(content) or _is_error_object(content):
        return _is_uncertain(content)
    return True


def _is_uncertain(failure: str) -> bool:
    """The failure's first line says so, or it names no reason: ``str(TimeoutError())`` is empty, which leaves
    ``Error posting message:``."""
    return failure.rstrip().endswith(":") or _UNCERTAIN.search(failure.partition("\n")[0]) is not None


def _is_error_object(content: str) -> bool:
    """A JSON object with a non-empty ``error``, as the image and sandboxed skill tools answer."""
    if not content.lstrip().startswith("{"):
        return False
    try:
        return bool(json.loads(content).get("error"))
    except ValueError:
        return False
