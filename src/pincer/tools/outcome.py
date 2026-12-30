"""Whether a tool's result says that nothing was done.

Many tools report a refusal or a failure as an ordinary result, for the model to read, so
``ToolResult.is_error`` alone does not tell whether a call changed anything.
"""

from __future__ import annotations

import json
import re

from pincer.integrations.google.calendar_conflicts import CONFLICT_MARKER
from pincer.mcp.calendar_alias import NOT_CONNECTED

#: Tools that run code of the model's choosing: an "Error" in their output may follow work already done
_RUNS_CODE = frozenset({"shell_exec", "python_exec", "run_skill_script"})
#: How such a result starts. `CONFLICT_MARKER` is the calendar overlap refusal, Google's and Microsoft 365's;
#: "is not configured" is `ToolRegistry.execute` answering for a tool without its settings
_NOTHING_DONE = re.compile(
    rf"\s*(?:Error\b|{re.escape(CONFLICT_MARKER)}|{re.escape(NOT_CONNECTED)}|\S+ is not configured: missing "
    r"|(?:Failed to|Could not|Cannot|Invalid|Refusing to) )"
)


def says_nothing_done(tool_name: str, content: str) -> bool:
    """True when the result reads as a refusal or a failure. When that is not certain (a timeout, output of
    code that ran) the answer is False: a needless "check the result" costs less than doing a thing twice."""
    if tool_name in _RUNS_CODE:
        return False
    if _NOTHING_DONE.match(content):
        return "timed out" not in content.partition("\n")[0].lower()
    return _is_error_object(content)


def _is_error_object(content: str) -> bool:
    """A JSON object with a non-empty ``error``, as the image and sandboxed skill tools answer."""
    if not content.lstrip().startswith("{"):
        return False
    try:
        return bool(json.loads(content).get("error"))
    except ValueError:
        return False
