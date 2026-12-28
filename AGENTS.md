# AGENTS.md

This file provides guidance to Codex (Codex.ai/code) when working with code in this repository.

## Project

Pincer (`pincer-agent`) is a self-hosted, security-first AI agent that operates across messaging channels (Telegram, WhatsApp, Discord, Slack, Signal, Email, Voice, Web) with 300+ native tools plus unlimited tools via MCP. Pure Python 3.14+ / `asyncio` — **no agent framework** (no LangChain, CrewAI, etc.), just provider SDKs (`anthropic`, `openai`) directly. The codebase is intentionally auditable. When building or extending LLM-facing functionality, prefer the latest Codex models and consult the `Codex-api` skill for current model IDs.

## Commands

Use `uv` (preferred). Tests run from the repo root; `pyproject.toml` sets `pythonpath = ["src"]` and `asyncio_mode = "auto"`.

```bash
uv sync --all-extras                 # install everything incl. dev + workspace MCP packages
uv run pytest                        # full suite
uv run pytest tests/test_agent.py    # one file
uv run pytest -k "test_approval" --no-cov   # by name filter
uv run pytest --cov=pincer --cov-report=term-missing

uv run ruff check .                  # lint
uv run ruff format .                 # format (CI fails on `ruff format --check .`)
uv run mypy src/                     # type check (strict)
uv run bandit -r src/pincer -ll -s B101,B104,B310,B608   # security scan

uv run pincer run                    # start agent (all configured channels)
uv run pincer doctor                 # 40+ config/security health checks
```

CI (`.github/workflows/ci.yml`) runs all of: pytest (incl. `src/ms365-mcp/tests/`), mypy on `src/`, `ruff check`, `ruff format --check`, and bandit. All must pass before merge.

Dashboard (React + Vite + TS in `dashboard/`, pnpm 10+): `cd dashboard && pnpm install && pnpm dev` (port 3000, proxies `/api` → `:8080`). CI runs `pnpm type-check`, `pnpm lint`, `pnpm test`.

## Architecture

**Agent loop** — `src/pincer/core/agent.py` is the ReAct (reason+act) brain: receive message → load session + memories → call LLM with available tools → if tool_call, execute (in sandbox, with approval) → feed result back → repeat until text → deliver → persist session/memory/cost. This single loop is shared across every channel.

**Channels** (`src/pincer/channels/`) — each subclasses `BaseChannel` (`base.py`); `router.py` (`ChannelRouter`) dispatches inbound messages into the agent and routes responses back to the originating channel. Channels are wired up centrally in `_run_agent()` in `src/pincer/cli.py` (~3000 LOC typer app). Every channel block follows the same sequence: **create → `set_identity_resolver` → start → append to channels/channel_map → `router.register`**. WhatsApp is the exception: `WhatsAppLifecycle` (`whatsapp_lifecycle.py`) registers it once an account is linked and connected, which may be long after the start, and unregisters it when the phone unlinks the device. Note `ChannelType` in `base.py` and the channel-color map in `dashboard/src/lib/constants.ts` must also be updated for a new channel.

**LLM providers** (`src/pincer/llm/`) — `base.py` defines `BaseLLMProvider` and the shared message/tool/response types. Providers (anthropic, openai, grok, deepseek, gemini, groq, mistral, ollama) implement that interface; `cost_tracker.py` tracks spend. Automatic failover between configured providers is handled at the config layer (`config/main.py` `validate_api_keys` reassigns `default_provider` if the chosen one lacks a key).

**Tools** (`src/pincer/tools/`) — `registry.py` (`ToolRegistry`, with `register`/`deregister`) holds all callable tools; `sandbox.py` runs untrusted skills in subprocesses (memory/CPU/filesystem/network limits); `approval.py` gates destructive tools (`shell_exec`, `python_exec`, `file_write`, `email_send`, writes to external APIs) behind an in-chat ✅/❌ prompt. Built-ins live in `builtin/`. `@tool(name=..., description=..., requires_approval=...)` registers a function.

**Skills** (`src/pincer/tools/skills/` + bundled in top-level `skills/`) — dynamically loaded `skill.yaml` manifest + `main.py`; AST-scanned before install, optionally signed, sandboxed at runtime. Manifest `permissions` are enforced by the sandbox (no declared permission = denied).

**Config** (`src/pincer/config/`) — `Settings` in `config/main.py` composes mixin classes (`LLMSettings`, `ChannelSettings`, `ToolSettings`, `APISettings`, `CoreSettings`, `MCPSettings`) via pydantic-settings. **Env prefix is `PINCER_`**; all fields use `Field(default=...)`. `pincer.toml` provides `[[mcp.servers]]` and integration config.

**Memory** (`src/pincer/memory/`) — cross-channel SQLite store with FTS5 full-text + optional vector embeddings + auto-summarization. **Identity** (`src/pincer/core/identity.py`) maps users across channels.

**Data layer** (`src/pincer/db/`, `models/`, `repositories/`, `services/`) — SQLModel models, per-domain repositories and services (issue #212); the runtime runs on SQLite or Postgres. Alembic migrations in `db/migrations/versions/` own the schema. Imports flow one way: `api/cli/voice/scheduler → services → repositories → models → db`.
- `db/engine.py` `get_engine()` gives one async engine per event loop and URL; `init_database()` is the one startup call that brings a database to head.
- `db/session.py` `session_scope()` is the unit of work; `DbSession` is the FastAPI dependency.
- `db/dialect.py` covers the SQL that differs between SQLite and Postgres (`upsert`, `json_contains`, `day_bucket`).
- `db/types.py` holds the column types that keep today's storage formats.
- `db/ids.py` mints every row id Pincer owns: a UUIDv7, `Uuid7` on the column (native `uuid` on Postgres, canonical string on SQLite). Every table's primary key is such an `id`. Identifiers that come from elsewhere — Twilio CallSids, phone numbers, W3C trace/span ids, the SHA-1 event key, the `pincer_user_id` name — stay as UNIQUE columns; look a row up by one with `BaseRepository.get_by(...)`. See [docs/migrations/README.md](docs/migrations/README.md#row-identifiers).
- Identities: a profile's `id` is what other tables point at (`profile_id`); its `pincer_user_id` is the name the CLI, TOML, API and JWT `sub` use. Tables that name a user in text keep that text and carry a nullable `profile_id` beside it (`models.identity.profile_ref`, filled on insert by `db.dialect.upsert` and the ORM flush); a rename or merge moves every such table with `follow_profile` (`repositories.identity.profile_owned()` finds them), unless it is declared `profile_ref(..., follows=False)` because its own repository moves it.
- Repositories never commit; services own the transaction.
- Raw `aiosqlite` is gone from the runtime; `tests/db/test_no_stray_sqlite.py` lists the few remaining test seams and fails on any new one.
- Test tables go on a private `registry()` so they stay out of Alembic's metadata. The `db_url` fixture runs a test on both dialects (Postgres needs `PINCER_TEST_PG_URL`).
- Where this departs from issue #212, on purpose:
  - Services take a database URL and open their own `session_scope()`; routers get them through `*ServiceDep` (`AuditServiceDep`, `CallsServiceDep`, …). `DbSession` is there for a route that needs a raw session, and none does yet.
  - Repositories return table models. The mapping to the old public dataclasses lives in the services (`_to_row`, `_as_dict`), not in `to_domain()` adapters.
  - No `Float32Blob` or `CIText`: embeddings are packed as float32 in `memory/sqlite.py`, and `phone_contacts` gets case-insensitivity from `func.lower()`, with the index built per dialect in the migrations.
  - The telemetry writes (`repositories/telemetry.py`) are precompiled `text()` upserts, not Core `upsert()`: building the statement per write cost ~7 ms of audio-loop time at 25 concurrent calls, against ~0.7 ms. The reads are Core `select()`.
  - `observability/ga_gate.py` counts blocked dials from the unified database, where `AuditLogger` writes, not from the legacy `audit.db`, which stopped receiving rows at migration 0003.

**Integrations** (`src/pincer/integrations/`) — `google/`, `ms365/`, `slack/` provide large REST-backed tool sets registered in `_run_agent()` when configured/authenticated.

**MCP** (`src/pincer/mcp/`) — full client (`client.py`, `manager.py`, `bridge.py`) plus an OAuth 2.0 authorization server under `mcp/auth/`. Workspace MCP packages live in `src/pincer-mcps`, `src/pomodoro-mcp`, `src/sqlite-vec-memory-mcp`, `src/ms365-mcp` (declared as uv workspace members in `pyproject.toml`).

**Security** (`src/pincer/security/`) — `doctor.py` powers `pincer doctor`; to add a check, implement a `_check_*` method and register it in `run_all()`. Also `firewall.py`, `audit.py` (structured JSON log of every action), `rate_limiter.py`.

**API auth** — the REST API is default-deny and authenticates identities, not a shared token: `api/server.py`'s middleware resolves the Bearer value as an access JWT or a per-identity API key (`services/auth.py` `AuthService`, primitives in `security/credentials.py`) and leaves the caller on `request.state.identity`; routes read it through `CurrentIdentity` / `InteractiveIdentity` (`api/auth.py`). Credentials live in `pincer_identity_credentials` and signed-in sessions in `pincer_auth_sessions` (refresh tokens are single-use; deleting the row is a logout), both managed with `pincer identity …`. Tests run with `PINCER_AUTH_DISABLED=true` (set in `tests/conftest.py`); a test about auth itself uses the `authed_app` fixture.

**Scheduler** (`src/pincer/scheduler/`) — `cron.py`, `proactive.py` (morning briefings), `triggers.py` (event-driven, e.g. Gmail pub/sub).

## Conventions

- Ruff: line length 120, target py312, rules `E,F,I,N,W,UP,B,SIM,TCH`.
- mypy is `strict`, but many modules are listed under `[[tool.mypy.overrides]]` in `pyproject.toml` with relaxed error codes — check there before fighting a type error in voice/channels/llm/tools modules.
- Async tests need no decorator (`asyncio_mode = "auto"`). Shared fixtures (`settings`, `mock_llm`, `session_manager`, `cost_tracker`, `tool_registry`, `sample_skill_dir`, `malicious_skill_dir`) are in `tests/conftest.py`.
- **Never add `__init__.py` to `tests/mcp/`** — it shadows the installed `mcp` package and breaks imports.
- Optional features are extras: `pip install "pincer-agent[mcp]"`, `[image]`, `[voice]`, `[slack]`, etc. (`[all]` for everything). Code must degrade gracefully when an extra isn't installed.
- Debug the agent loop with `PINCER_LOG_LEVEL=DEBUG pincer run`.
