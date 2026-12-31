# MCP Server — Exposing Pincer to External Clients

Pincer can act as an MCP server itself, exposing its tools to any MCP-compatible client — Claude Desktop, Cursor, VS Code, another Pincer instance, or any custom client that speaks the [Model Context Protocol](https://modelcontextprotocol.io).

This is the **outbound** direction of MCP. See [MCP Client guide](../guides/mcp-guide.md) for the **inbound** direction (Pincer consuming external MCP servers).

Pincer supports two modes:

| Mode | Command | Description |
|------|---------|-------------|
| **Embedded** | `pincer run` | MCP server runs inside the full agent — approval prompts go to your phone |
| **Standalone** | `pincer mcp serve` | MCP server only — no agent, no channels, approval via policy/CLI/webhook |

---

## What this enables

| External client | What it can do through Pincer |
|-----------------|-------------------------------|
| Claude Desktop | Call Pincer's web search, email, calendar, memory tools |
| Cursor / VS Code | Trigger shell commands, read/write files, search memory |
| Another Pincer instance | Agent-to-agent delegation — one Pincer delegates tasks to another |
| Custom MCP client | Access any tool Pincer has, including third-party skills |

**The key feature:** approval-gated tools (email send, shell exec, file write, voice calls) still require user confirmation — proxied to your Telegram, WhatsApp or Teams chat with Pincer (see [Approvals for MCP tool calls](#approvals-for-mcp-tool-calls)). Claude Desktop can request a shell command, and the approval prompt appears on your phone.

---

## Setup

### 1. Install with MCP extras

```bash
uv pip install "pincer-agent[mcp]"
```

### 2. Enable in `pincer.toml`

```toml
[mcp.server]
enabled = true
host    = "127.0.0.1"   # Localhost only (default, recommended)
port    = 18800          # Default port
path    = "/mcp"         # Endpoint path

# Tools to expose (conservative defaults — only read-only tools)
expose_tools = [
    "email_check",
    "calendar_today",          # alias: today's events, in the calendar's timezone
    "memory_search",
    # Opt-in: full calendar read and search
    # "google__list_events",
    # "google__search_events",
]
```

### 3. Start Pincer

```bash
pincer run
```

The MCP server starts on `http://127.0.0.1:18800/mcp`.

---

## Available tools

All Pincer built-in tools can be exposed. Configure which ones via `expose_tools`:

| Tool name | What it does | Approval required? |
|-----------|-------------|-------------------|
| `web_browse` | Navigate URLs and extract content | No |
| `email_check` | Read a mailbox's inbox (see the note below) | No |
| `email_send` | Draft and send email (see the note below) | **Yes** |
| `calendar_today` | Today's Google Calendar events (MCP-only alias over `google__list_events`; "today" is the calendar's own day) | No |
| `google__list_events` / `google__search_events` / `google__get_event` | Read Google Calendar | No |
| `google__create_event` / `google__update_event` | Create or change calendar events (a time overlapping busy events is refused unless `allow_overlap` is set) | **Yes** |
| `shell_exec` | Run shell commands | **Yes** |
| `python_exec` | Execute Python code | **Yes** |
| `file_read` | Read local files | No |
| `file_write` | Write local files | **Yes** |
| `memory_search` | Search conversation memory | No |
| `voice_call` | Make phone calls via Twilio | **Yes** |

> **The email tools answer "not configured" over MCP.** They work on the calling identity's own mailbox, and an MCP call carries no Pincer identity, so the credentials (user-only settings) are never set. `email_check` stays in the default `expose_tools`, but until MCP calls carry an identity it returns *"email_check is not configured: missing username, password. Add them in Settings."* The instance's own sender (`PINCER_EMAIL_SMTP_HOST`, …) is never used instead, and a server's `env` or `headers` cannot reference it either: `${PINCER_EMAIL_PASSWORD}`, `${PINCER_SYSTEM__MAIL__USERNAME}` and the other `system.mail` names resolve to an empty value (with a warning), also as a `:-$` fallback.

When an MCP client calls an approval-required tool, an approval prompt goes to a Telegram, WhatsApp or Teams chat before the tool executes. See [Approvals for MCP tool calls](#approvals-for-mcp-tool-calls).

> Web search is no longer a Pincer built-in — it lives in its own MCP server (`src/pincer-mcps/websearch_server.py`, see [MCP Servers](mcp-servers.md)). To re-expose it here, enable a `websearch` entry under `[[mcp.servers]]` in `pincer.toml`, then add `"websearch__search"` to `expose_tools` above.

### The `pincer_ask_user` tool

This tool is always exported (it cannot be removed from the expose list). It lets external MCP clients send a question directly to you via your messaging channel and wait for your reply:

```
pincer_ask_user(question="What email address should I send this to?")
```

The user receives the question in Telegram/WhatsApp, replies, and the MCP client gets the response. No other MCP server offers this — it gives external tools a direct line to the human.

---

## Full configuration reference

```toml
[mcp.server]
enabled = true               # Must be explicitly set to true (default: false)
host    = "127.0.0.1"        # Bind address; use 127.0.0.1 for local-only (recommended)
port    = 18800              # Port number
path    = "/mcp"             # URL path for the MCP endpoint

# Tools to expose to MCP clients (whitelist — nothing exposed by default)
expose_tools = [
    "web_browse",
    "email_check",
    "calendar_today",
    "memory_search",
    "file_read",
    # Add tools you want external clients to access
    # (e.g. "websearch__search", once you've enabled the "websearch"
    # entry under [[mcp.servers]])
]
```

There is no separate `approval_tools` list in config — the approval requirement is inherited from Pincer's global tool configuration. Tools that require approval in the agent loop also require approval when called by MCP clients.

### Approvals for MCP tool calls

An MCP call has no chat of its own, so Pincer picks one:

- **Where the prompt goes.** The Telegram, WhatsApp or Teams chat where a known, active identity last wrote to Pincer. A guest's message never makes them the approver. Web chat and voice can't show these prompts, so they are never picked.
- **Pinning the approver.** In a setup with several identities, the last one to write would be asked, which may be a teammate. Set `approver` to ask only one identity:

  ```toml
  [mcp.server]
  approver = "alice"   # a pincer_user_id; unset or "" = the last known identity to write
  ```

  `pincer run` warns at startup if `approver` is not an active identity. Unset or `""` means not pinned. A non-string or a value of only spaces stops the MCP server with a startup error, so it never falls back to asking anyone; the MCP client servers (`[[mcp.servers]]`) still load.
- **What the prompt looks like.** It says `Requested by: an MCP client` above the tool name.
  - On **Telegram** you answer with the card's buttons.
  - On **WhatsApp** and **Teams** a typed answer must carry the prompt's 4-digit code, e.g. `yes 4821` or `no 4821`. A bare "yes" or any other message goes to the agent as usual (in a WhatsApp group it must still address Pincer with the trigger word, a reply or a mention; the coded answer doesn't need to), so a "yes" meant for the agent's own question can't approve the MCP call. On WhatsApp a 👍 / 👎 reaction on the prompt also answers it.
- **One prompt at a time on WhatsApp and Teams.** A typed answer can't say which prompt it is for, so a second prompt to the same user waits for the first: up to 30 s for an MCP client's prompt (so the client is still there), 150 s for one the agent raised. If it waits longer, it is not shown. A request the MCP client cancels is dropped without showing its prompt.

What the MCP client gets back when the tool did not run:

| Result | Meaning |
|--------|---------|
| `[Denied] User declined to execute <tool>` | The user said no |
| `[Not approved] The approval request for '<tool>' expired without an answer…` | Nobody answered within 2 minutes |
| `[Not approved] … no active approver chat on Telegram, WhatsApp or Teams…` | Nobody to ask: no known identity (or not the pinned `approver`) has written there yet, or the one recorded was deactivated |
| `[Not approved] … the user still had another approval prompt open…` | The prompt was never shown because an earlier one stayed open |
| `[Not approved] Approval for '<tool>' could not be requested (internal error)…` | The prompt couldn't be delivered, or the identity check failed; see the log |

---

## Connecting Claude Desktop

Add Pincer to your Claude Desktop MCP config (`~/Library/Application Support/Claude/claude_desktop_config.json` on macOS):

```json
{
  "mcpServers": {
    "pincer": {
      "url": "http://127.0.0.1:18800/mcp"
    }
  }
}
```

Restart Claude Desktop. Pincer tools appear in the tool list automatically.

> Claude Desktop must run on the same machine as Pincer when using localhost.

---

## Connecting Cursor

Open Cursor settings → MCP → Add server:

```json
{
  "pincer": {
    "url": "http://127.0.0.1:18800/mcp"
  }
}
```

---

## Remote access (non-localhost)

By default, the MCP server only accepts connections from `127.0.0.1`. To expose it to other machines, change the bind address and **enable OAuth**:

```toml
[mcp.server]
enabled = true
host    = "0.0.0.0"   # Accept from any interface
port    = 18800

expose_tools = ["email_check", "memory_search"]
```

> **Never expose the MCP server to the internet without OAuth or a VPN.** Without auth, anyone who can reach the port can call your tools. Use a VPN or SSH tunnel for remote access.

OAuth is built into Pincer's MCP server — see the OAuth section below for configuration.

---

## OAuth 2.1

Pincer ships a full OAuth 2.1 authorization server for authenticating external MCP clients (Claude Desktop, Cursor, or any compliant client). It implements:

- **PKCE** (RFC 7636, S256 mandatory) — standard browser-based authorization flow
- **Dynamic Client Registration** (RFC 7591) — clients self-register; no manual whitelist
- **Authorization Server Metadata** (RFC 8414) — autodiscovery at `/.well-known/oauth-authorization-server`
- **Protected Resource Metadata** (RFC 9728) — resource descriptor at `/.well-known/oauth-protected-resource`
- **Token Revocation** (RFC 7009) — `/revoke` endpoint
- **Ed25519 JWT signing** — access tokens signed with an Ed25519 key (`~/.pincer/mcp_signing_key.pem`, chmod 0o600)
- **Localhost bypass** — requests from `127.0.0.1`/`::1`/`localhost` skip auth entirely (on by default)

### Enabling OAuth

```toml
[mcp.server]
enabled = true
host    = "0.0.0.0"   # or "127.0.0.1" for local-only
port    = 18800

[mcp.server.auth]
enabled          = true
localhost_bypass = true   # Localhost clients need no token (default: true)
token_lifetime   = 3600   # Access token lifetime in seconds (default: 3600)
refresh_token_lifetime = 86400  # Refresh token lifetime (default: 86400)
dcr_enabled      = true   # Allow dynamic client registration (default: true)
dcr_max_clients  = 20     # Maximum dynamic clients (default: 20)
default_scopes   = "tools:read resources:read"
max_scopes       = "tools:all resources:read prompts:read admin:ask_user offline_access"

# Optional: pre-register a static client (e.g. if client can't do DCR)
# [[mcp.server.auth.static_clients]]
# client_id   = "my-cursor"
# client_name = "Cursor"
# redirect_uris = ["http://127.0.0.1:*/callback"]
# grant_types = ["authorization_code", "refresh_token"]
# auto_consent = false
```

### How Claude Desktop / Cursor connects

No special client config is needed. When the client makes its first unauthenticated request to `/mcp`, it receives:

```
HTTP 401
WWW-Authenticate: Bearer resource_metadata="http://host:18800/.well-known/oauth-protected-resource"
```

The client fetches the metadata documents, registers itself via DCR, and opens a browser to complete the PKCE flow. The user sees a consent page, approves, and the client receives an access token. All subsequent requests include `Authorization: Bearer <token>`.

### OAuth endpoints

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/.well-known/oauth-protected-resource` | GET | RFC 9728 resource metadata |
| `/.well-known/oauth-authorization-server` | GET | RFC 8414 server metadata |
| `/.well-known/jwks.json` | GET | Ed25519 public key (JWK Set) |
| `/authorize` | GET | PKCE authorization endpoint |
| `/authorize/consent` | POST | Consent form submission |
| `/token` | POST | Token endpoint (`authorization_code`, `refresh_token`, `client_credentials`) |
| `/register` | POST | Dynamic Client Registration (RFC 7591) |
| `/revoke` | POST | Token revocation (RFC 7009) |

### Scopes

| Scope | What it grants |
|-------|---------------|
| `tools:read` | List and describe available tools |
| `tools:execute` | Call tools (requires approval if tool needs it) |
| `tools:all` | Full tool access (implies `tools:read` + `tools:execute`) |
| `resources:read` | Read MCP resources |
| `prompts:read` | List and read prompt templates |
| `admin:ask_user` | Use `pincer_ask_user` — send questions to your messaging channel |
| `offline_access` | Request a refresh token |

### Claude Desktop config (remote server)

```json
{
  "mcpServers": {
    "pincer": {
      "url": "http://your-server:18800/mcp"
    }
  }
}
```

Claude Desktop handles OAuth automatically — it reads the `WWW-Authenticate` header and completes the PKCE flow without manual token management.

### Localhost connections

Localhost connections (`127.0.0.1`, `::1`, `localhost`) bypass OAuth automatically when `localhost_bypass = true` (the default). No token or browser flow required for local clients. This preserves the existing behavior for users running Claude Desktop on the same machine as Pincer.

---

## Agent-to-agent: Pincer → Pincer

You can run multiple Pincer instances and have one delegate to another via MCP.

**Instance A** (the "orchestrator" — your primary agent):
```toml
# pincer.toml on machine A
[[mcp.servers]]
name      = "research_agent"
transport = "streamable-http"
url       = "http://192.168.1.100:18800/mcp"  # Machine B's IP
approval_required = ["*"]  # Approve all cross-agent tool calls
```

**Instance B** (the "specialist" — running on another machine or in Docker):
```toml
# pincer.toml on machine B
[mcp.server]
enabled      = true
host         = "0.0.0.0"
port         = 18800
expose_tools = ["websearch__search", "web_browse", "memory_search"]

# Machine B also needs to consume the websearch MCP server as a client
# so "websearch__search" lands in its tool registry before re-exporting it:
[[mcp.servers]]
name      = "websearch"
transport = "stdio"
command   = "python"
args      = ["src/pincer-mcps/websearch_server.py"]
env       = { API_KEY = "${PINCER_TAVILY_API_KEY}", KEENABLE_API_KEY = "${KEENABLE_API_KEY}", WEB_SEARCH_PROVIDER = "${WEB_SEARCH_PROVIDER}" }
```

Now the orchestrator on machine A can say "search for recent papers on MCP security" and delegate the web search to the specialist on machine B. Each instance maintains its own memory, budget, and audit trail.

---

## Standalone mode — `pincer mcp serve`

Run Pincer's MCP server without launching the full agent. Useful for:
- **Secure MCP gateway** — expose a controlled set of tools to your whole team
- **Headless deployment** — server/CI environment where messaging channels are not needed
- **Development** — test MCP integrations without a full Pincer stack

```bash
# Start standalone server with policy-based auto-approval
pincer mcp serve

# Interactive approval via terminal prompt
pincer mcp serve --approval cli

# Webhook-based external approval
pincer mcp serve --approval webhook

# Override host/port
pincer mcp serve --host 0.0.0.0 --port 9000

# Debug logging
pincer mcp serve --verbose
```

### Approval modes in standalone

| Mode | How it works | Use case |
|------|-------------|----------|
| `policy` (default) | Auto-approve/deny per `[mcp.server.approval_policy]` config | Headless, automated |
| `cli` | Interactive `y/N` prompt in the terminal | Foreground, interactive |
| `webhook` | POST to `mcp.server.webhook_url`, poll for decision | Custom approval UI |

### Approval policy config

```toml
[mcp.server.approval_policy]
read        = "approve"   # auto-approve read-only tools (memory_search, file_read, …)
write       = "deny"      # auto-deny write tools (file_write, email_send, …)
destructive = "deny"      # auto-deny destructive tools (shell_exec, python_exec, …)
unknown     = "deny"      # auto-deny unclassified tools
default     = "deny"      # catch-all default
```

### Sampling (LLM access for connected servers)

In MCP, sampling is a request from a server to its client: an MCP server asks the
client's LLM to complete something. `pincer run` and `pincer mcp serve` answer these
requests from the servers they connect to (`[[mcp.servers]]`). The section lives under
`[mcp.server]` for historical reasons, but it has nothing to do with the exported
server: clients of Pincer's own server can't sample through it.

```toml
[mcp.server.sampling]
enabled        = true
model          = "claude-sonnet-5-5"
budget_per_day = 5.00    # USD — resets at midnight UTC
max_tokens     = 1024

[[mcp.servers]]
name     = "trusted_server"
# ...
sampling = true          # only servers that opt in can sample (default false)
```

Which LLM answers depends on the command:

- `pincer run` uses the agent's default provider, with its failover providers. On a
  provider other than `anthropic`, leaving out `model` uses that provider's own default
  model. So does a `claude-*` `model` on a provider that speaks the OpenAI API.
- `pincer mcp serve` calls the Anthropic API and requires `PINCER_ANTHROPIC_API_KEY`.

The model that is sent needs a `[pricing]` entry, unless its provider is free (a
compatible endpoint with no API key). `pincer run` refuses to start without one when a
server has opted in.

Disabled by default, and off for every server until its `[[mcp.servers]]` entry sets
`sampling = true` (or `PINCER_MCP_SERVER_<n>_SAMPLING=true`): a server that samples
chooses the prompts that reach the model and spends Pincer's LLM key and budget, so
enable it only for servers you trust. There is no per-request confirmation.

- Pincer advertises sampling only when it is enabled and has an LLM to answer
  with; otherwise enabling it logs a warning.
- A server's model preferences don't override `model`.
- `budget_per_day` counts each call's priced cost, input and output tokens alike.
  Requests are answered one at a time, so concurrent ones can't spend past it.
  Each Pincer process counts it separately, from zero at startup. Sampling also counts
  against `PINCER_DAILY_BUDGET_USD`, which all processes share.
- A refused request (sampling off, daily budget, unsupported content such as audio,
  tools or stop sequences) comes back to the server as an MCP error, never as model text.
  When the LLM call itself fails, the server gets `[Sampling error: the request failed]`;
  the error is only logged.
- A model that can't turn reasoning off can use up a small `max_tokens` before it writes
  anything. The server then gets an error saying so, not an empty reply.
- A request the server drops while the LLM is answering still counts against both budgets.

---

## CLI management

```bash
# Start standalone MCP server
pincer mcp serve

# Check server export config
pincer mcp server status

# Print Claude Desktop / Cursor client config JSON
pincer mcp server config
```

**`pincer mcp server status` output:**

```
MCP Server — http://127.0.0.1:18800/mcp

  Status:         running
  Uptime:         14m 23s
  Tools exposed:  4 (email_check, calendar_today, memory_search, pincer_ask_user)
  OAuth:          disabled (localhost only)

  Connected clients: 1
    claude-desktop  connected 8m ago  12 calls
```

---

## Security model

**Principle of least privilege:** The MCP server exposes nothing by default. You explicitly whitelist each tool in `expose_tools`.

**Approval gate preserved:** Approval-required tools always prompt the user through their messaging channel, regardless of whether the call comes from the agent loop or an MCP client. An external tool cannot bypass approval; when nobody can be asked, the call is refused.

**Localhost-first:** The server binds to `127.0.0.1` by default. Changing this requires explicit config and is flagged by `pincer doctor`.

**Audit trail:** Every inbound MCP call is logged to the same audit log as agent loop calls — with timestamp, tool name, argument lengths (not values), and outcome.

**`pincer doctor` checks:**

| Check | What it verifies |
|-------|-----------------|
| `mcp_oauth_enabled` | OAuth is enabled when host is not localhost |
| `mcp_server_not_exposed` | Server is not bound to 0.0.0.0 without auth |

---

## Troubleshooting

**Claude Desktop doesn't see Pincer tools**
- Confirm `pincer run` is running and MCP server started: `pincer mcp server status`
- Check the URL in Claude Desktop config matches your `host:port`
- Restart Claude Desktop after adding the server config

**Tool call returns "tool not found"**
- The tool may not be in `expose_tools` — check `pincer mcp server status`
- All exposed tools are prefixed with `pincer_` in the MCP namespace (e.g., `pincer_email_check`)

**Approval prompt not appearing**
- The prompt goes to the Telegram, WhatsApp or Teams chat where a known identity last wrote to Pincer, never to web chat. Send Pincer a message there first; until then the MCP client gets "no active approver chat".
- With `approver` set, only that identity is asked: it must be an active identity (`pincer identity list`) and must have written to Pincer on one of those channels. A startup warning says when it isn't active.
- A guest (a sender with no identity while the guest gate is on) is never asked.
- On WhatsApp and Teams a prompt waits while another prompt to the same user is open, and is dropped if that takes too long ("another approval prompt open").
- Make sure Pincer's messaging channel is running and reachable, and check `pincer doctor` for channel health. An "internal error" result means delivery or the identity check failed; the log has the cause.

**Typing "yes" doesn't approve on WhatsApp or Teams**
- MCP prompts there need the prompt's code: reply `yes 4821` (the code is in the prompt). A bare "yes" goes to the agent.

**Connection refused from remote machine**
- Default bind is `127.0.0.1` — change to `0.0.0.0` in config
- Check firewall rules: `port 18800` must be open
- Consider using a VPN or SSH tunnel instead of opening the port publicly

**OAuth token rejected**
- Localhost connections bypass OAuth — no token needed if client is on the same machine
- Access tokens expire after `token_lifetime` seconds (default: 3600) — the client should refresh automatically using the refresh token if `offline_access` scope was granted
- If the signing key on disk changes (e.g. after server reinstall), all existing tokens become invalid — clients need to re-authorize
- Check `/.well-known/oauth-authorization-server` is reachable from the client's machine

**Client registration fails**
- DCR is limited to `dcr_max_clients` dynamic clients (default: 20) — restart Pincer to clear dynamic registrations
- Redirect URIs must be HTTPS or localhost HTTP — other schemes are rejected
