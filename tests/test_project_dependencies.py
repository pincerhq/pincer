"""What the base install declares for the modules core code imports at module level."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _base_dependencies() -> set[str]:
    declared = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["dependencies"]
    return {re.split(r"[<>=!~\[ ;@]", requirement, maxsplit=1)[0].lower() for requirement in declared}


def test_httpx2_is_a_base_dependency_because_the_anthropic_client_module_imports_it() -> None:
    """`pincer.llm.anthropic_http` imports `httpx2` outright: a base install must not get it only as a
    transitive dependency of the `anthropic` pin."""
    source = (ROOT / "src" / "pincer" / "llm" / "anthropic_http.py").read_text()

    assert re.search(r"^import httpx2$", source, re.MULTILINE)  # precondition: the module imports it
    assert "httpx2" in _base_dependencies()
