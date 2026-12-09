# MCP Client + Server Guide

Pincer is both a full **MCP 1.x client** *and* an **MCP OAuth 2.0 Authorization Server**. It supports the [Model Context Protocol](https://modelcontextprotocol.io) — the open standard for connecting AI agents to external tools.

- **As a client:** any MCP-compliant server (GitHub, Slack, Postgres, file system, browser automation, Home Assistant, and thousands more) can expose its tools to Pincer with a few lines of config.
- **As a server:** Pincer's own 304 first-party tools (see `docs/TOOLS_CATALOG.md` in the repository) can be exposed to external MCP clients via OAuth 2.0 with PKCE, JWT access tokens, and scope-based access control.

MCP tools appear identically to built-in tools in the agent loop. The LLM calls them, the user sees the same approval prompts, and everything goes through the same audit log.

---

## Installation

MCP support is an optional extra:

```bash
uv pip install "pincer-agent[mcp]"
# or
pip install "pincer-agent[mcp]"
```

This installs:
- `mcp>=1.8.0` — the official MCP Python SDK
- `PyJWT[crypto]>=2.8.0` — for MCP server OAuth 2.1 with Ed25519 JWT signing
- `cryptography>=42` — Ed25519 key generation and signing

---

## Quick Start

Create a `pincer.toml` file next to your `.env`:

```toml
[mcp]
enabled = true

[[mcp.servers]]
name      = "filesystem"
transport = "stdio"
command   = "npx"
args      = ["-y", "@modelcontextprotocol/server-filesystem", "/tmp"]
```

Start Pincer — MCP servers connect automatically at startup:

```bash
pincer run
```

The agent now has filesystem tools available. Send it a message like "list all files in /tmp" and it will call the MCP tool directly.

---

## Configuration

### `pincer.toml` reference

```toml
[mcp]
enabled     = true   # Global kill switch (default: true)
max_servers = 10     # Max concurrent MCP connections (default: 10)
tool_prefix = true   # Prefix tool names with server name (default: true)
                     # Example: github__create_issue, postgres__query

[[mcp.servers]]
name      = "github"               # Unique identifier (alphanumeric + underscore only)
transport = "stdio"                # "stdio" or "streamable-http"
command   = "npx"                  # Executable to run (stdio only)
args      = ["-y", "@modelcontextprotocol/server-github"]
env       = { GITHUB_PERSONAL_ACCESS_TOKEN = "${GITHUB_TOKEN}" }
sandbox   = true                   # Subprocess isolation (default: true)
sandbox_memory_mb = 0              # 0 = no RLIMIT_AS limit (default); set only for binaries with known-bounded VA usage
approval_required = ["create_*", "delete_*", "merge_*"]  # Glob patterns
timeout           = 30             # Per-call timeout in seconds (default: 30)
max_retries       = 2              # Reconnect attempts before disabling (default: 2)
sampling          = false          # Let this server sample through Pincer's LLM (default: false; see [mcp.server.sampling])
enabled           = true           # Can be toggled off without removing (default: true)

[[mcp.servers]]
name      = "postgres"
transport = "stdio"
command   = "npx"
args      = ["-y", "@modelcontextprotocol/server-postgres", "${DATABASE_URL}"]
env       = { DATABASE_URL = "${PINCER_DATABASE_URL}" }
sandbox   = true
approval_required = ["*"]          # Require approval for ALL tools
timeout           = 60
```

### Transport types

| Transport | When to use | Required fields |
|-----------|-------------|-----------------|
| `stdio` | Local processes (`npx`, Python scripts, Go binaries) | `command`, `args` |
| `streamable-http` | Remote servers, Docker containers | `url` |

### HTTP transport

```toml
[[mcp.servers]]
name      = "remote_tools"
transport = "streamable-http"
url       = "http://localhost:3000/mcp"
headers   = { Authorization = "Bearer ${REMOTE_MCP_TOKEN}" }
approval_required = ["write_*"]
timeout           = 60

# OAuth 2.1 (PKCE or client_credentials) — for servers that require auth
# Pincer discovers the authorization server automatically from the 401 response.
oauth_enabled       = true            # Enable OAuth client flow
oauth_client_id     = ""              # Pre-registered client_id (optional — DCR used if omitted)
oauth_client_secret = ""              # For client_credentials grant (optional)
```

When `oauth_enabled = true`, Pincer:
1. Detects the `WWW-Authenticate: Bearer resource_metadata="..."` header on the first 401
2. Fetches `/.well-known/oauth-protected-resource` and `/.well-known/oauth-authorization-server`
3. Registers itself via Dynamic Client Registration (RFC 7591) if no `oauth_client_id` is set
4. Opens a browser for the PKCE authorization flow and captures the callback locally
5. Stores the resulting token (keyring → `~/.pincer/mcp_tokens.json` → memory) and refreshes it automatically

---

## Tool naming

When `tool_prefix = true` (the default), each MCP tool is namespaced with its server name using double underscores:

```
github__create_issue
github__list_notifications
postgres__query
filesystem__read_file
```

This prevents collisions when multiple servers expose tools with the same name. If two servers would produce the same final tool name, Pincer refuses to register the duplicate and logs a warning.

To disable prefixing:

```toml
[mcp]
tool_prefix = false
```

> **Warning:** Disabling prefixes on multiple servers risks tool name collisions. Pincer blocks conflicting registrations.

---

## Approval patterns

`approval_required` controls which MCP tools require user confirmation before execution.

| Pattern | Meaning |
|---------|---------|
| not set | Every tool requires approval **(default)** |
| `["*"]` | Every tool requires approval (explicit) |
| `["create_*", "delete_*"]` | Only tools matching these globs require approval; all others run freely |
| `["!read_*"]` | All tools EXCEPT those matching the negative glob require approval |
| `["!*"]` | No tools require approval — negative glob matches everything, all auto-approve |

**Priority order:**

1. Glob patterns matched against tool name (positive `pattern` and negative `!pattern`)
2. Patterns provided but no match → **auto-approve** (tool not in the allowlist)
3. MCP tool annotations (`destructiveHint` → require, `readOnlyHint` → don't)
4. **Default: require approval** — fail-safe when no patterns are configured at all

---

## Environment variable config

If you prefer not to use `pincer.toml`, configure servers entirely via environment variables:

```bash
PINCER_MCP_ENABLED=true

PINCER_MCP_SERVER_1_NAME=filesystem
PINCER_MCP_SERVER_1_TRANSPORT=stdio
PINCER_MCP_SERVER_1_COMMAND=npx
PINCER_MCP_SERVER_1_ARGS=-y,@modelcontextprotocol/server-filesystem,/tmp

PINCER_MCP_SERVER_2_NAME=github
PINCER_MCP_SERVER_2_TRANSPORT=stdio
PINCER_MCP_SERVER_2_COMMAND=npx
PINCER_MCP_SERVER_2_ARGS=-y,@modelcontextprotocol/server-github
PINCER_MCP_SERVER_2_ENV_GITHUB_PERSONAL_ACCESS_TOKEN=${GITHUB_TOKEN}
PINCER_MCP_SERVER_2_APPROVAL=create_*,delete_*
PINCER_MCP_SERVER_2_TIMEOUT=30
PINCER_MCP_SERVER_2_SAMPLING=false    # true lets this server sample through Pincer's LLM
PINCER_MCP_SERVER_2_SANDBOX=true
```

Env var servers are merged with `pincer.toml`. If a server with the same name exists in both, the env var version wins.

---

## Local overrides — `pincer.local.toml`

Place a `pincer.local.toml` file next to `pincer.toml` to override or extend the base config without modifying the committed file. This is useful for machine-specific servers, developer credentials, or staging endpoints that should not be checked into version control.

```toml
# pincer.local.toml — add to .gitignore
[mcp]
max_servers = 20          # raise the cap locally

[[mcp.servers]]
name      = "filesystem"  # same name as in pincer.toml — merged into that entry, field by field
transport = "stdio"
command   = "npx"
args      = ["-y", "@modelcontextprotocol/server-filesystem", "${HOME}"]

[[mcp.servers]]
name    = "websearch"  # same name as in pincer.toml — only override enabled, keep everything else
enabled = false

[[mcp.servers]]
name      = "local_db"    # new entry, only on this machine
transport = "stdio"
command   = "python"
args      = ["tools/local_db_server.py"]
```

Merge rules:

- All scalar and mapping fields (`enabled`, `max_servers`, `tool_prefix`, `[mcp.server]` sub-fields) in `pincer.local.toml` override the corresponding value from `pincer.toml`.
- `[[mcp.servers]]` entries are matched by `name`. A local entry with the same name as a base entry is **merged into it field by field** — fields present in the local entry override the base value, fields left out are inherited from the base entry; entries with new names are appended. The merge is one level deep: table fields such as `env` and `headers` are replaced as a whole, not merged key by key. If the local entry changes `transport`, the previous transport's exclusive fields (`command`/`args`/`env` for stdio, `url`/`headers` for streamable-http) are dropped rather than inherited.
- Environment variables still take precedence over both files.

File `pincer.local.toml` is already in `.gitignore` and does not part of this repo at any case. It is completely your local config.

## CLI commands

### Status and inspection

```bash
# Show all configured servers and their current connection status
pincer mcp list

# Test connection to a specific server (connects, lists tools, disconnects)
pincer mcp test github

# List all registered MCP tools across all connected servers
pincer mcp tools

# Filter to a specific server
pincer mcp tools --server github

# Show live connectivity status
pincer mcp status
```

**`pincer mcp list` output:**

```
MCP Servers (2 configured)

  Name         Transport  Status     Tools  Sandbox  Uptime
  ────────────────────────────────────────────────────────────
  github       stdio      connected     12  yes      3m 42s
  filesystem   stdio      connected      8  yes      3m 42s

  Total tools registered: 20
```

### Manual tool invocation

```bash
# Call a tool directly for debugging (bypasses agent loop)
pincer mcp call github list_notifications
pincer mcp call github search_repositories --arg query=pincer
pincer mcp call postgres query --arg sql="SELECT count(*) FROM users"
```

### Registry: discover and install

```bash
# Search the MCP Registry and ClawHub
pincer mcp search "github"
pincer mcp search "database" --registry mcp
pincer mcp search "automation" --registry clawhub

# Install from registry (AST scan runs automatically)
pincer mcp install github-mcp

# Install with a custom server name
pincer mcp install github-mcp --name my_github

# Install without the security scan (not recommended)
pincer mcp install github-mcp --no-scan

# Scan a package without installing
pincer mcp scan github-mcp

# Remove a server (removes from pincer.toml, cleans up staging)
pincer mcp uninstall github
```

### MCP server (expose Pincer to external clients)

```bash
pincer mcp serve            # Start a standalone Pincer MCP server (no agent/channels)
pincer mcp server status    # Show whether the export server is enabled + its config
pincer mcp server config    # Print MCP client config JSON (Claude Desktop / Cursor)
```

There is no `mcp server start`/`stop` — `pincer mcp serve` runs the standalone
server in the foreground (Ctrl+C to stop); when running the full agent, the
export server starts and stops with `pincer run`.

See [MCP Server guide](../core-components/pincer-mcp-server.md) for the full server export guide.

---

## sqlite-vec-memory — Semantic Memory Backend

Pincer ships a bundled MCP server (`src/sqlite-vec-memory-mcp/`) that stores conversation memory as vector embeddings using `sqlite-vec` and ONNX. It can be used as a drop-in replacement for the default SQLite memory backend — with semantic (nearest-neighbour) search instead of FTS5.

### When to use MCP memory

| | SQLite (default) | MCP (`sqlite-vec-memory`) |
|---|---|---|
| Setup | Zero config | Requires `pincer.toml` entry |
| Search | FTS5 full-text | Semantic vector similarity |
| CLI commands | Full stats (SQL) | Approximate stats (list-based) |
| Portability | Local file | Can point at a remote server |

### Enable

Add the server to `pincer.toml`:

```toml
[[mcp.servers]]
name      = "sqlite-vec-memory"
transport = "stdio"
command   = "uv"
args      = ["run", "--project", "src/sqlite-vec-memory-mcp", "memory-server"]
```

Switch the backend:

```bash
# .env or environment
PINCER_MEMORY_BACKEND=mcp
PINCER_MEMORY_MCP_SERVER=sqlite-vec-memory   # default, can be omitted
```

Start Pincer — memory is now stored and retrieved via the MCP server:

```bash
pincer run
```

### CLI memory commands with MCP

All `pincer memory` subcommands detect the active backend and connect to it automatically:

```
$ pincer memory stats
Backend: mcp  server=sqlite-vec-memory
Memory Stats
  Total memories: 142
  Users:          3
  general: 89
  profile: 53
```

If the MCP server is not running or not in `pincer.toml`, the command exits with a clear error.

### Memory tagging

Memories are stored with two tags so the server can filter by user or category independently:

| Tag | Example |
|-----|---------|
| `user:{pincer_user_id}` | `user:john` |
| `category:{category}` | `category:profile` |

The `pincer_user_id` is the unified cross-channel identity — the same ID regardless of whether the user wrote from Telegram, WhatsApp, or Slack.

### Tool selection (tool RAG)

Every provider takes a long tool list at a price (OpenAI-compatible APIs even
reject more than 128 tools), so when the registry holds more than
`PINCER_TOOL_SELECTION_MAX` tools (default 50, at most 127: the bound keeps
OpenAI's limit out of reach on any wire, also after a failover), each chat turn
sends only:

1. the `PINCER_TOOL_SELECTION_DEFAULT` tools (phone, `send_file`/`send_image`,
   schedules and skills by default; names or `fnmatch` patterns, comma-separated;
   setting it replaces the whole list),
2. every tool of the memory server (`PINCER_MEMORY_MCP_SERVER`),
3. tools already called in the conversation,
4. the tools that best match the request, filling the slots up to
   `PINCER_TOOL_SELECTION_MAX` minus `PINCER_TOOL_SELECTION_HEADROOM` (default
   15, so 35 tools).

A tool that is sent brings its *companions*, the tools it is used with. A
tool and its companions are sent together or not at all, so a cut never
separates them, not even when the always-sent tools pass the cap. A
conversation's saved list that lacks a tool's companions gets them appended on
its next turn. Every Google Docs tool brings the ones that read, edit and
find an existing document (`google__get_doc_content`,
`google__get_doc_structure`, `google__insert_text`, `google__replace_text`,
`google__search_drive_files`, `google__list_recent_files`). Every Drive tool
brings Drive search, recent files and file metadata. So a turn that ranks only
`google__create_doc` can still open a document made in an earlier conversation.
At debug level, each ranked turn logs the Google tools it left out.

When a task needs a tool that was not sent, the model calls `find_tools` with a
short description of the task.
- Under `pincer run`, it is always sent, ahead of the default tools, and
  declared normally in deferred mode, whatever `PINCER_TOOL_SELECTION_DEFAULT`
  holds. The system prompt tells the
  model to use it.
- The best matches from the memory server's index, with their companions, are
  sent from the model's next step on, as head tools.
- A scheduled run limited to `allowed_tools` searches only those.
- Without the memory server, `find_tools` fails with a tool error saying that
  tool search is unavailable. Repeated failures count toward the agent's
  consecutive-error stop. The standalone API server does not register it.

A conversation's first selection goes out in registry order. Later turns keep
that list and append, at the end, the tools they need that it lacks: the three
kinds above that are missing, plus the top `PINCER_TOOL_SELECTION_HEADROOM`
ranked matches. The tools already sent stay the same prompt prefix, so the
provider's cache keeps hitting (on Anthropic, a turn that appends tools still
re-writes the cache once, because the tools come first in the prompt). The list is kept with the
session, so it survives a restart, and a conversation stored before selection
reached Anthropic selects its list on its next turn. Appending stops at
`PINCER_TOOL_SELECTION_MAX`; the list is selected afresh, which costs one cache miss, only when it has
no room for a tool the turn needs: a head tool it lacks, or a top-ranked match it lacks while no slot is free
(only the top `MAX` minus the head matches count, up to `HEADROOM`: the ones a fresh list could hold). Scheduled and other headless runs select fresh on every run. Voice
calls keep their own tool filter and do not use the selector.

When tools 1-3 are more than a fresh list fills (`MAX - HEADROOM`), they are all
sent, so fewer than `HEADROOM` slots stay free and the best ranked matches
take those; a warning says so once and names the fix: raise
`PINCER_TOOL_SELECTION_MAX` or shorten `PINCER_TOOL_SELECTION_DEFAULT`. When
they exceed `MAX`, the tail is cut (recently called tools first, then memory
tools from the end, then default tools) and a warning names what was dropped,
once per distinct set.

On a turn where selection applies, orphaned tool calls and results in the history
are repaired before the turn's tools are chosen, on every wire, and the repaired
session is saved ("Repaired orphaned tool pairs" at INFO). Known limit: when the
always-sent tools take the free slots of a fresh list (above about 35 of them), a
full list is selected afresh, in registry order, only on a turn whose top matches
(as many as the head leaves slots for) include a tool it lacks, and the matches
appended earlier are dropped; while those top matches are unchanged the list is kept. A conversation in list mode (OpenAI wire,
a model other than Sonnet 5.5, a fallback to list) re-writes its tool block cache
on that turn, deferred mode is not affected. Known gap: once the memory server has
offered its ranking tool, selection counts it as able to rank until restart; if its
index never syncs, an Anthropic-only deployment still trims in registry order.

An explicit `PINCER_TOOL_SELECTION_HEADROOM` must stay below `MAX`: with the
default `MAX` of 50, a headroom of 50 or more fails at startup unless you also
raise `MAX`.

Without the memory server connected (the standalone `pincer serve`, or a
`pincer run` that does not configure it or whose server is down) there is nothing to rank on and no memory tools, so
a selector could only cut the registry in registry order. There it only selects
(default and recent tools first, then registry order) when an OpenAI-wire
provider is reachable, whose 128-tool limit can bite, and sends every tool
otherwise: an Anthropic-only deployment keeps sending its whole list, with no
deferred mode (that needs the selector). Pincer asks on every turn, so a memory
server that connects later turns selection on from then (the conversation's next
request re-writes its tools and system prompt cache once, because the tools sent
and the prompt's tool hints change), and once it has been seen connected a drop
does not switch selection off under a conversation; nothing reverses it. While it
waits, one INFO line says that every tool is sent as a list. With
the memory server connected, `pincer run` selects above the cap, and the web chat
shares that agent.

**Deferred tools (`anthropic` with `claude-sonnet-5-5`).** On the built-in
`anthropic` provider and that model (no other, and no compatible endpoint unless
`PINCER_TOOL_CHANGES_PROVIDERS` names it), the
growing list above would re-write Claude's prompt cache on every append, because
the tools come first in the prompt. So there Pincer declares every registered
tool once, in registry order: the default tools and the memory server's tools
normally, all others with `defer_loading` (which the API does not bill). The
tools the selector picks reach the model in a system-role `tool_addition`
message placed after the user message of the turn that picked them (beta
`inline-tools-2026-09-15`), and the declared tools never change, nor does the
system prompt, which is built from the whole registry in this mode (its tool
hints and its MCP server block cover every tool). User and tool-result messages
store the names of the tools they surfaced (`tool_additions`, migration 0039; a
skill load's ride on the last tool result of its step), so the additions are
sent again in place on every request and after a restart. A turn names the tools of its list
that the conversation has not been given yet: after a compaction or a cut the
next turn surfaces what went with the removed messages, and a conversation whose
list was built before this (or on OpenAI) is surfaced whole by its first turn,
about 208 tokens per surfaced tool, once ($0.0005 per tool at the 5-minute write
rate; 15 tools are 3,125 tokens). The record is written on every wire, so a
conversation that fails over keeps it. A request retried after a history cut
surfaces, in that same request, the tools the cut messages had surfaced.
Scheduled and other headless runs work the same way; voice calls do not use it.
The session's tool list is unchanged and is what OpenAI-wire requests and a
failover send. The documentation also names Opus 4.8, 5 and 5.5, Fable 5, 5.1 and
5.2, Mythos 5, 5.1 and 5.2 and Haiku 5.5 for this beta; they are not measured
here, so they keep the list, as does every other model.

A tool is surfaced once in a whole request: a name that an earlier addition of
the request already carries is left out of a later one. A turn whose core set is
empty (no default tool and no memory server tool is registered for it, for
example a headless `allowed_tools` subset) is sent in list mode, because the API
wants one tool declared normally. Deferred mode is decided by the primary
provider alone: a turn that fails over from Claude to an OpenAI-wire provider
sends the conversation's list, about `MAX - HEADROOM` tools, with the system
prompt built for the deferred request, so the prompt names tools that request
does not carry (issue #300); and a conversation whose primary is OpenAI-wire and
whose failover is Claude sends Claude the appending list, so an addition
re-writes its prompt cache as before. Both are bounded to the failed-over
request.

A server compaction of a deferred conversation repeats the turn it summarizes (the same declared tools, system prompt
and additions), so the compaction call is a cache read. The next turn surfaces the tools of the replaced messages
again, once: one addition after the compaction block (it follows the turn's user message), or, after a summary-model
compaction (an endpoint without server compaction), the last exchange's record in place plus one addition for the
rest. The session's tool list does not change, the size estimate that decides when to compact ignores the records,
and a conversation fails over to an OpenAI-wire provider with its list in the same order and comes back to Claude
with its additions unchanged. The compaction block reports the tools it summarized (`tool_changes`); Pincer sends
the block back unchanged and its own addition after it names the same tools again, which the API accepts (measured
live). A compaction the endpoint rejects for the tool-changes beta (or the thinking-binding beta) switches that feature off
for it like any other request and is asked again in the same call, list-shaped; one the endpoint rejects for the
compaction beta itself fails the call, and the summary model compacts instead.

An endpoint that rejects the beta falls back by itself. These answers switch
deferred tools off for that endpoint only:

- `inline-tools-2026-09-15` named as an unknown beta in an `anthropic-beta`
  header error;
- `defer_loading` or `tool_addition: Extra inputs are not permitted`;
- "`tool_addition` blocks require anthropic-beta: <beta>" (what a gateway that
  strips our header gets; measured live on Anthropic direct);
- the schema's own 400 to a `tool_addition` message from an endpoint that does
  not know the beta: `messages.N.role: Input should be 'user' or 'assistant'`,
  or `Input tag 'tool_addition' found using 'type'` (these two are matched but
  unmeasured live: no such endpoint was available).

Pincer then logs one WARNING naming the endpoint and quoting the matched text of
its answer (at most 200 characters, never the rest of its message), retries the
same call with the conversation's list and no additions and no beta, and sends the
list from then on. The switch lasts until restart, so a restart costs one
rejected request per endpoint; the next turn's system prompt follows the tools
sent again, the rest of the failed turn keeps the whole-registry prompt, and
`/api/doctor` of the running agent lists the switch. A call is retried as long as
an answer switches something off, so an endpoint that rejects its betas one field
at a time (a gateway that strips the `anthropic-beta` header: the binding field,
then the addition, then a stored compaction block) answers the first message
after at most three retries, with one WARNING per feature. Any other 400,
including Pincer's own (an addition naming an undeclared tool, a cache
breakpoint on a deferred tool), fails the call and switches nothing off. A
compatible endpoint is tried deferred only when `PINCER_TOOL_CHANGES_PROVIDERS`
lists it (`none` lists no endpoint) and `PINCER_SERVER_COMPACTION_PROVIDERS` lets
it take betas; the default is `anthropic`, so Foundry stays on the list. A gateway
that rejects the fields in a wording not listed here fails that message: pass one
live request after listing it.

Measured live on Anthropic direct, `claude-sonnet-5-5`, 234 tools, cold cache:
deferred definitions are not billed (a probe counted 9,443 prompt tokens against
51,810 with every tool declared) and a turn that appends tools cost 6.5 times less
than editing the tool list; the first request of a conversation costs $0.046
against $0.208 (22.3%, from unrounded totals) with `PINCER_PROMPT_CACHE_TTL=1h` and $0.033 against $0.131
at `5m`; a five-turn script costs $0.086 against $0.241 (35.7%) at `1h`; no thinking
block was dropped and the tools and the system prompt were read from the cache on
every request. Known limit: with adaptive thinking the addition of the previous
turn is written again by the next request (`thinking: between_tools` reads it
back), which raises the second request from $0.007 to $0.014; Pincer does not
change the thinking setting for it. Whether that miss depends on the model having
thought in its previous reply is not established (one run). The 20 always-included
tools are 5,278 tokens.

The ranking query is the user's message plus the end of the assistant message
it answers, so a short "ja, bitte" to a proposal still ranks the proposed tool.
When a skill is loaded mid-turn (`load_skill`, in chat and in scheduled
actions), the turn's tools are selected again with the skill's text first, so
the skill can reach tools the message didn't rank; tools already called stay,
and a scheduled action still picks only from its `allowed_tools`. The system
prompt is rebuilt with the new set, so its tool hints match. In deferred mode
the prompt never changes: the skill's newly ranked tools arrive in a
`tool_addition` message directly after the tool results of the step that loaded
the skill, recorded on the last of those results (so it is sent again in place
on later requests). A failed load (`Error: no skill named …`), or a skill whose
tools the conversation already holds, adds nothing; in list mode a skill load
appends to the conversation's list.

A `tool_addition` message always follows a whole run of consecutive user
messages or tool results, never one of them in the middle: the API takes a
system message only as the last entry or before an assistant message. A user
message that was saved without a reply therefore no longer makes every later
request of the conversation invalid.

Ranking runs on the memory server: its `tool_index_sync` / `tool_index_search`
tools embed tool names and descriptions with
`sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2`
(`TOOL_EMBED_MODEL`), so requests in German, Ukrainian and other languages
rank correctly. The index lives in the server's memory; Pincer re-syncs it after
a restart. These two tools carry `meta={"pincer_internal": true}`, which keeps
them out of the LLM's tool list and out of `pincer mcp` output.

The index is built in the background at startup. The stdio server Pincer runs
itself downloads the memory and tool models once (about 300 MB) into
`fastembed_cache/` under the data directory (`PINCER_DATA_DIR`), set by
`FASTEMBED_CACHE_PATH` in `pincer.toml`. The `sqlite-vec-memory-mcp` Docker
image bakes both models into `/app/models` at build time.

A turn waits at most `PINCER_TOOL_SELECTION_TIMEOUT` seconds (default 3) for
the ranking. Without it, steps 1-3 are followed by the rest of the registry in
registration order. The cause is logged once, naming the dropped tools, and at
debug level after that:

| Cause | Level |
|---|---|
| Memory server not connected, ranking error or timeout | warning |
| Index still being built (cold start), memory server without a tool index (older image) | info |
| Message with no text (e.g. image only) | debug |

Turn the feature off with `PINCER_TOOL_SELECTION_ENABLED=false`.

`tests/test_tool_index_multilingual.py` checks the real model's ranking for
five tasks in 24 European languages; it downloads the model, so it runs only
with `PINCER_RUN_EMBEDDING=1`.

---

## OAuth 2.0 Authorization Server

When running Pincer as an MCP server, it exposes a full OAuth 2.0 Authorization Server so external MCP clients can authenticate and access a scoped subset of Pincer's 304 first-party tools. Implementation lives in `src/pincer/mcp/auth/`.

### Endpoints

| Endpoint | Purpose |
|---|---|
| `GET /.well-known/oauth-authorization-server` | RFC 8414 server metadata |
| `GET /authorize` | Authorization endpoint (PKCE required) |
| `POST /token` | Token endpoint (code → access/refresh tokens) |
| `POST /introspect` | RFC 7662 token introspection |
| `POST /revoke` | RFC 7009 token revocation |
| (consent UI) | User-facing approval page for requested scopes |

### Features

- **PKCE** — `S256` code challenge required for all authorization requests
- **JWT access tokens** — signed via Ed25519 using `PyJWT[crypto]>=2.8.0`
- **Refresh tokens** — rotated on each use; old tokens revoked
- **Scope enforcement** — fine-grained scopes map to tool groups (e.g. `admin:email`, `admin:memory`, `admin:ask_user`); see `src/pincer/mcp/auth/scopes.py`
- **Token storage** — SQLite-backed, with optional OS keyring (`keyring` package) for secrets at rest
- **Bearer middleware** — protects MCP tool routes; invalid/expired/insufficient-scope tokens return 401/403

### Configuration

```toml
[mcp]
enabled = true

[mcp.oauth]
enabled = true
issuer = "https://your-pincer-host.example"
signing_key_path = "~/.pincer/mcp_signing_key.pem"   # Ed25519 private key
access_token_ttl_seconds = 3600
refresh_token_ttl_seconds = 2592000                  # 30 days
```

First-run provisioning is automatic — there is no CLI setup step:

- The Ed25519 signing key is generated on first use and persisted to `signing_key_path` (mode `0o600`).
- MCP clients self-register via Dynamic Client Registration (`POST /register`, RFC 7591); there is no manual client add/list command.

---

## Sandbox isolation

When `sandbox = true` (the default for stdio servers), Pincer runs each MCP server in an isolated subprocess:

1. **Sanitized environment** — the subprocess starts with a minimal base env. Only variables explicitly declared in `env` are passed in. Your `PINCER_*` secrets, `AWS_*` credentials, `OPENAI_*` keys, etc. are never visible to MCP subprocesses.

2. **Isolated working directory** — the subprocess starts in a fresh temporary directory, not your project root.

3. **Memory cap** — `sandbox_memory_mb` sets an upper bound via OS resource limits. Exceeding it causes the subprocess to be killed.

4. **Process group management** — on shutdown, Pincer sends SIGTERM to the entire process group, waits 5 seconds, then sends SIGKILL if the process hasn't exited.

**Blocked env var prefixes** (never passed to MCP subprocesses):

```
PINCER_*   AWS_*    GOOGLE_*    AZURE_*
OPENAI_*   ANTHROPIC_*          DATABASE_*
SECRET_*   SSH_*    GPG_*       GITHUB_TOKEN
```

> **macOS note:** `RLIMIT_AS` memory limits are not enforced on macOS due to a kernel limitation. The env sanitization and working directory isolation still apply. Use Docker for enforced memory limits in production.

Set `sandbox = false` only if the server legitimately needs your full environment:

```toml
[[mcp.servers]]
name    = "my_trusted_server"
sandbox = false   # Only for servers you control and fully trust
```

---

## Health monitoring and reconnection

Pincer runs background health checks every 60 seconds. If a server fails the ping, it attempts reconnection with exponential backoff:

| Attempt | Wait |
|---------|------|
| 1st retry | 2 seconds |
| 2nd retry | 4 seconds |
| After `max_retries` exhausted | Server disabled for session |

A disabled server's tools are deregistered from the agent loop and logged to the audit trail. Restart Pincer to re-enable disabled servers.

---

## Prompt injection protection

MCP tool outputs from external servers are treated as **untrusted data**. Before returning output to the agent, Pincer's security gate scans for common prompt injection patterns:

- `ignore all previous instructions`
- `you are now a ...`
- `<system>` tags
- `IMPORTANT: override`
- `forget everything`
- And more

When a pattern is detected, the output is still returned (to avoid breaking functionality) but prefixed with a warning that tells the LLM to treat the content as data, not instructions. The event is flagged in the audit log.

---

## `pincer doctor` MCP checks

`pincer doctor` includes 11 MCP-specific security checks:

| Check | What it verifies |
|-------|-----------------|
| `mcp_config_valid` | `pincer.toml` parses without errors; all required fields present |
| `mcp_sandbox_enabled` | All stdio servers have `sandbox = true` |
| `mcp_no_plaintext_secrets` | `pincer.toml` contains no hardcoded tokens (only `${VAR}` refs) |
| `mcp_tool_count` | Total enabled servers within `max_servers` limit |
| `mcp_env_vars` | All `${VAR}` references in `env` are resolved at runtime |
| `mcp_collisions` | Multiple servers with `tool_prefix = false` risk name collisions |
| `mcp_servers` | stdio `command` executables exist in `PATH` |
| `mcp_oauth_enabled` | MCP server export has OAuth enabled |
| `mcp_server_not_exposed` | Server is not bound to a non-localhost address without auth |
| `mcp_injection_alerts` | Informational — prompt injection events in recent audit log |

---

## Common server examples

### GitHub

```toml
[[mcp.servers]]
name      = "github"
transport = "stdio"
command   = "npx"
args      = ["-y", "@modelcontextprotocol/server-github"]
env       = { GITHUB_PERSONAL_ACCESS_TOKEN = "${GITHUB_TOKEN}" }
approval_required = ["create_*", "delete_*", "merge_*", "update_*"]
```

Requires Node.js (`brew install node`). Get a token at [github.com/settings/tokens](https://github.com/settings/tokens) with `repo` scope.

### PostgreSQL

```toml
[[mcp.servers]]
name      = "postgres"
transport = "stdio"
command   = "npx"
args      = ["-y", "@modelcontextprotocol/server-postgres", "${DATABASE_URL}"]
env       = { DATABASE_URL = "${DATABASE_URL}" }
approval_required = ["*"]
timeout           = 60
```

### Local filesystem

```toml
[[mcp.servers]]
name      = "filesystem"
transport = "stdio"
command   = "npx"
args      = ["-y", "@modelcontextprotocol/server-filesystem", "/home/user/documents"]
approval_required = ["write_file", "delete_file", "move_file", "create_directory"]
```

### Brave Search

```toml
[[mcp.servers]]
name      = "brave_search"
transport = "stdio"
command   = "npx"
args      = ["-y", "@modelcontextprotocol/server-brave-search"]
env       = { BRAVE_API_KEY = "${BRAVE_API_KEY}" }
approval_required = ["brave_search_local"]  # only flag local filesystem searches
```

### Slack

```toml
[[mcp.servers]]
name      = "slack"
transport = "stdio"
command   = "npx"
args      = ["-y", "@modelcontextprotocol/server-slack"]
env       = { SLACK_BOT_TOKEN = "${SLACK_BOT_TOKEN}", SLACK_TEAM_ID = "${SLACK_TEAM_ID}" }
approval_required = ["post_message", "send_*"]  # Approve sending, allow reading
```

### Home Assistant (remote)

```toml
[[mcp.servers]]
name      = "home_assistant"
transport = "streamable-http"
url       = "http://homeassistant.local:8123/mcp"
headers   = { Authorization = "Bearer ${HA_TOKEN}" }
approval_required = ["*"]  # Approve all home automation actions
timeout           = 15
```

---

## Troubleshooting

**Server fails to connect at startup**

Pincer logs a warning and continues — a failed MCP server doesn't block startup. Check:

```bash
pincer mcp test github   # Shows the exact error
```

Common causes:
- `npx` not in PATH (`brew install node`)
- Package doesn't exist — run the command manually first
- Missing env var — check `${VAR}` is set in your shell

**Tools not appearing in the agent**

```bash
pincer mcp tools   # See what was registered
```

- Tool names are prefixed: `github__search_repositories`, not `search_repositories`
- Check if the server actually connected: `pincer mcp list`
- If `tool_prefix = false`, check for name collision warnings in logs

**Approval prompt not appearing**

- When patterns are configured, unmatched tools are **auto-approved** (allowlist mode)
- With no patterns configured (`approval_required` absent), every tool requires approval
- Check the pattern: `create_*` matches `create_issue` but not `delete_issue`

**Server keeps disconnecting**

- Health checks run every 60 seconds; failures trigger reconnection with backoff
- After `max_retries` exhausted, the server is disabled — restart Pincer to re-enable
- Check `pincer mcp status` for current state

**Environment variable not visible in subprocess**

When `sandbox = true`, only explicitly declared `env` vars are passed to the subprocess:

```toml
env = { MY_VAR = "${MY_VAR}" }  # Declare every env var the server needs
```

**macOS: memory limit not enforced**

This is expected — `RLIMIT_AS` is not supported on macOS. Env sanitization and working directory isolation still apply. Use Docker for enforced limits.
