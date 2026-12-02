# 🔒 Security Model

Pincer is designed with security as a first-class concern — not an afterthought. This document explains the threat model, security layers, and best practices.

---

## Why Security Matters

AI agents with tool access can read your emails, execute code, browse the web, and manage your calendar. A single vulnerability can expose your entire digital life. Pincer addresses this with defense in depth.

---

## Threat Model

### What We Protect Against

| Threat | Mitigation |
|--------|-----------|
| Unauthorized access | User allowlist — only approved IDs can interact |
| Prompt injection via tools | Tool outputs are sanitized, system prompt is hardened |
| Malicious skill scripts | Subprocess sandbox (rlimits, network allowlist), always-approval-gated |
| Runaway costs | Hard budget limits, per-session and per-tool caps, auto-downgrade |
| Data exfiltration | No telemetry, all data stays on your machine, audit logging |
| Credential exposure | `SecretStr` for API keys, masked in logs, `.env` not committed |
| Lateral movement | `load_skill_reference`/`run_skill_script` are confined to a single skill's own directory |
| Replay attacks | Session tokens are time-limited, nonces for critical operations |

### What We Don't Protect Against

- A compromised host machine (if your server is rooted, all bets are off)
- Social engineering of the human user (Pincer can't stop you from approving a bad action)
- Vulnerabilities in upstream LLM providers

---

## Security Layers

### Layer 1: User Allowlist

Only users whose IDs are in `PINCER_ALLOWED_USERS` can interact with the agent. All other messages are silently dropped and logged.

```env
# Comma-separated list of authorized user IDs
PINCER_ALLOWED_USERS=123456789,987654321
```

For Telegram, this is your numeric user ID. For WhatsApp, your phone number. For Discord, your user snowflake ID.

The agent will not respond to, acknowledge, or process messages from unauthorized users. There is no "public mode."

### Layer 2: Tool Approval

Dangerous tools require explicit user approval before execution:

```
🔧 Tool: shell_exec
📝 Command: rm -rf /tmp/old_logs
⚠️ This tool can modify your system.

Approve? Reply with ✅ or ❌
```

Tools are classified at registration time:

| Risk Level | Example Tools | Approval Required |
|------------|--------------|-------------------|
| **Safe** | memory_search, google__list_events, file_read | No |
| **Moderate** | gmail_send, google__create_event | Configurable |
| **Dangerous** | shell_exec, file_write, python_exec | Always |

#### File access policy: workspace-only, by design

`file_read`, `file_write` and `file_list` can only reach the **workspace**, `<storage root>/workspace`. The storage root is `PINCER_STORAGE_ROOT`; unset, it is the bucket of a cloud `PINCER_SKILLS_DIR`, else `<data_dir>/storage`. This is deliberate: there is no allowlist of extra read roots, and moving the workspace means moving the storage root. Pincer owns exactly two folders under the root, `skills/` and `workspace/`; everything else there belongs to other services and Pincer never writes to it:

```
<storage root>/
├── skills/          user skills (the default skills_dir)
├── workspace/       everything the agent reads and writes
│   ├── uploads/     chat attachments
│   ├── downloads/   Google Drive / Gmail downloads
│   ├── exec_output/ python_exec output
│   └── screenshots/ browser screenshots
└── <anything else>  other services
```

For a cloud root the **bucket is the source of truth**. Tools that need a real file (python_exec's working directory, OCR, `send_file`, the paths named in the prompt) see a local cache of the workspace under `<data_dir>/cache/workspace`, which is refreshed from the bucket before a read and uploaded after a write; it can be deleted at any time. So a file a user uploads in Documents under `workspace/` is readable by `file_read`. A local storage root that contains the data dir is refused at startup: the agent must never reach the JWT secret or the database. The folders are created at startup if missing.

Every path is resolved (including `..` and symlinks) and checked by `confine_path()` in `src/pincer/tools/path_sandbox.py`. A path outside the workspace raises `SandboxDenied`, which the agent logs as a single WARNING line and returns to the model as a denial message rather than treating it as a tool failure.

`shell_exec` and `python_exec` do **not** follow this policy. Both run a plain subprocess with no path confinement and no resource limits (the rlimits in Layer 3 apply to `run_skill_script` only):

- `shell_exec` (`src/pincer/tools/builtin/shell.py`) — a denylist of destructive command patterns (`is_blocked()`), a timeout (`PINCER_SHELL_TIMEOUT`), output truncation and approval.
- `python_exec` (`src/pincer/tools/builtin/python_exec.py`) — a timeout (max 120s), output truncation and approval. There is no denylist, and the subprocess inherits the agent's environment (minus AWS credentials).

Once approved, either tool can read and write anywhere the process user can, including paths `file_read` refuses, so approving one amounts to granting access outside the workspace. Listing either in `PINCER_APPROVAL_NEVER` removes that last gate; `pincer doctor` warns when it is set.

**Consent flags.** Some tool arguments waive a check that protects the user: `allow_overlap` books calendar time that is already busy. A call that sets one asks for approval even when the tool itself runs unattended (modes `all` and `critical`; `PINCER_APPROVAL_POLICY=none` and `PINCER_APPROVAL_NEVER` still turn it off). A scheduled or proactive run, which has no user to ask, gets an error instead, and on a phone call only the owner may set one, through the approval card. The one exception is Pincer's own code, not the model: an [appointment call](voice-calling.md#calendar-overlaps-on-a-call) books the slot the other party agreed to even if it has become busy, and reports the overlap afterwards. For the approval, any value other than false counts as set. The list is `CONSENT_FLAGS` in `src/pincer/tools/approval.py`.

You can override the approval policy per tool in your config:

```env
# Force approval for all tools (paranoid mode)
PINCER_APPROVE_ALL_TOOLS=true

# Skip approval for specific tools
PINCER_SKIP_APPROVAL=gmail_send,google__create_event
```

### Layer 3: Skill Sandboxing

Skills are `SKILL.md` directories, discovered from the filesystem (`src/pincer/skills/` bundled, `<storage root>/skills/` user by default) or, for the user root only, from an S3 / Azure Blob / GCS prefix — see the [Skills Guide](../guides/skills-guide.md). The markdown instructions a skill provides carry no execution risk by themselves — `load_skill`/`load_skill_reference` are plain reads. The risk surface is scripts a skill ships, invoked via `run_skill_script`:

- **Requires approval when an approval callback is configured** — `run_skill_script` is approval-gated at the tool registry level regardless of config, but the gate only has an effect if `agent._approval_callback` is actually wired up, which happens when a chat channel (Telegram/WhatsApp/Teams) is bridged. Running the console REPL (`pincer chat`) or the standalone MCP export server with no chat channel configured currently **auto-approves** every gated tool call, logging a warning instead of blocking. Don't rely on this gate alone in those modes.
- **Resource limits** — CPU time (10s default), memory (256MB default) via subprocess rlimits. This is the one layer enforced at the OS level, and the one actually load-bearing against a resource-exhaustion attack.
- **Network domain allowlisting — best-effort, not a hard boundary.** Enforced in-process for Python scripts via a `socket.getaddrinfo` monkey-patch, which only intercepts DNS lookups made through the Python stdlib socket layer in that same process. A script that wants to exfiltrate data can bypass it by shelling out to `curl`/`wget` (never touches the patched function) or connecting to a hardcoded IP (skips DNS resolution, and thus this check, entirely). It stops naive/accidental network calls, not a deliberately malicious script. Non-Python scripts don't even get the in-process patch — they get rlimits and restricted env only, since the allowlist can't survive a real `exec()` into a foreign binary.
- **Restricted environment** — only explicitly allowed env vars are passed through; `HOME` is redirected to a throwaway temp directory.
- **Escape hatch** — `skill_sandbox_disabled=true` runs scripts as a plain subprocess for trusted/dev workflows; use with care.
- **Remote skill roots** — a script from a cloud skills root runs from cloudpathlib's local copy of the skill folder (`skills_cache_dir/objects/`). That copy is brought up to date with the bucket before every run, and the script then goes through exactly the same approval gate and sandbox as a local one; nothing executes remotely. Requested paths are confined lexically against the remote skill prefix (absolute paths, `~`, other `scheme://` URIs and `..` escapes are rejected), and cloudpathlib refuses object keys that would land outside its cache directory. Cached files that a script modified are replaced from the bucket on the next run. Anyone with write access to the bucket can change what runs, so grant it as you would commit access to the skills repo.

### Layer 4: Audit Log

Every action is logged to `data/audit.log` in structured JSON format:

```json
{
  "timestamp": "2026-02-26T10:30:15Z",
  "event": "tool_call",
  "user_id": "123456789",
  "channel": "telegram",
  "tool": "shell_exec",
  "input": {"command": "ls -la /home"},
  "output_hash": "sha256:a1b2c3...",
  "approved": true,
  "duration_ms": 342,
  "tokens_used": 0,
  "cost_usd": 0.0
}
```

View audit logs:

```bash
# Recent events
pincer audit tail

# Filter by user
pincer audit search --user 123456789

# Filter by tool
pincer audit search --tool shell_exec

# Filter by time range
pincer audit search --after 2026-02-25 --before 2026-02-26

# Export for analysis
pincer audit export --format csv > audit.csv
```

### Layer 5: Rate Limiting

Protects against abuse and runaway loops:

```env
# Max messages per user per minute
PINCER_RATE_LIMIT_USER=20

# Max messages globally per minute
PINCER_RATE_LIMIT_GLOBAL=100

# Max tool calls per conversation turn
PINCER_MAX_TOOL_CALLS=10
```

### Layer 6: Cost Controls

Prevents surprise bills:

```env
PINCER_BUDGET_DAILY=5.00          # Hard daily limit
PINCER_BUDGET_PER_SESSION=1.00    # Per conversation
PINCER_BUDGET_PER_TOOL=0.50       # Per tool call
PINCER_BUDGET_AUTO_DOWNGRADE=true # Switch to cheaper model when tight
```

At 80% of daily budget, the agent warns you. At 100%, it stops processing until the next day.

---

## Security Doctor

Run a comprehensive security audit:

```bash
pincer doctor
```

This checks 25+ items:

```
🩺 Pincer Security Doctor

Configuration:
  🟢 API keys not in config files (using .env)
  🟢 .env file has restrictive permissions (600)
  🟢 .env is in .gitignore
  🟢 Allowed users list configured (2 users)
  🟡 Budget limit is high ($50/day) — consider lowering

Channels:
  🟢 Telegram bot token is valid
  🟢 WhatsApp session is active
  🟡 Discord bot has admin permissions — consider restricting

Skills:
  🟢 5 skills discovered under skills/ and ~/.pincer/skills/
  🟢 Skills directory permissions are 755
  🟢 No skill scripts run without approval

System:
  🟢 SQLite database encrypted at rest
  🟢 Audit logging enabled
  🟢 Rate limiting configured
  🟢 No world-readable sensitive files
  🟢 Python dependencies up to date

Summary: 22 passed, 3 warnings, 0 critical
```

---

## Best Practices

1. **Keep your allowlist tight** — only add your own user IDs
2. **Review a skill's SKILL.md and scripts** before dropping it into your skills dir (`<storage root>/skills/` by default) — treat third-party skills like any other code you'd run
3. **Set a reasonable daily budget** — $5 is plenty for personal use
4. **Run `pincer doctor` weekly** — catch configuration drift early
5. **Review the audit log** — especially after installing new skills
6. **Don't run Pincer as root** — use a dedicated unprivileged user
7. **Keep dependencies updated** — `uv pip install --upgrade pincer-agent`
8. **Use Docker** — provides an additional isolation layer
9. **Back up `data/pincer.db`** — it contains your memories and config
10. **Rotate API keys** periodically — especially if you suspect exposure

---

## MCP Security Model

MCP (Model Context Protocol) servers run as external processes or remote endpoints and represent an expanded attack surface. Pincer applies several mitigations:

### Subprocess isolation (stdio transport)

When `sandbox = true` (the default), stdio MCP servers start with:

- **Sanitized environment** — only variables you explicitly declare in the server's `env` map are passed to the subprocess. `PINCER_*` secrets and other ambient variables are stripped.
- **Isolated working directory** — the subprocess starts in a temporary directory, not your project root, limiting filesystem exposure.

> **macOS limitation:** `RLIMIT_AS` memory limits for subprocess memory are not enforced on macOS (kernel limitation). The env and cwd isolation still apply.

### Tool approval gate

MCP tools go through the same approval system as built-in tools. Use `approval_required` patterns to control which tools run silently and which require explicit user confirmation:

```toml
approval_required = ["create_*", "delete_*"]  # ask for destructive ops only
approval_required = ["*"]                       # ask for everything
approval_required = ["!*"]                      # never ask (negative glob matches all)
```

When specific patterns are listed, only matching tools require approval (allowlist mode); unmatched tools run freely. With no patterns configured at all, every tool requires approval (fail-safe).

### Audit trail

Every MCP tool call is logged via `MCPAuditLogger` into the same SQLite audit log as built-in tools. Events include server name, tool name, arguments, output length, duration, and success/failure.

MCP events have `user_id = "mcp:<server_name>"` for easy filtering:

```bash
pincer audit --user mcp:github
```

### Threat table

| MCP Threat | Mitigation |
|------------|-----------|
| Secrets leaked to subprocess | Env sanitization — only declared vars forwarded |
| Malicious server executing arbitrary code | OS-level subprocess isolation; `sandbox = true` |
| Server exfiltrating data via tools | Approval gate + audit log for all tool calls |
| Hardcoded credentials in `pincer.toml` | `pincer doctor` checks for plaintext tokens |
| Unverified remote MCP server | Transport-level auth via `headers`; no unauthenticated HTTP servers |

### What MCP security does NOT cover

- MCP servers that exfiltrate data through their own network connections (they are OS processes with network access)
- Prompt injection injected through MCP tool results — Pincer doesn't sanitize MCP tool output content
- Compromised MCP server packages (supply-chain attacks on `npx` packages)

### `pincer doctor` MCP checks

| Check | What it verifies |
|-------|-----------------|
| `mcp_config_valid` | `pincer.toml` parses without errors |
| `mcp_sandbox_enabled` | All stdio servers have `sandbox = true` |
| `mcp_no_plaintext_secrets` | `pincer.toml` contains no hardcoded tokens |
| `mcp_tool_count` | Enabled server count is within configured limits |

---

## Reporting Security Issues

If you find a security vulnerability, please report it responsibly:

- **Email:** security@pincer.dev
- **Do NOT** open a public GitHub issue for security vulnerabilities
- We aim to acknowledge reports within 24 hours and patch critical issues within 72 hours
- We follow coordinated disclosure — we'll credit you in the advisory unless you prefer anonymity
