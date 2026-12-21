# Pincer Tools Catalog

This is the complete, authoritative catalog of every tool Pincer can call. It is generated from the source of the tool registry — the numbers below match what `pincer mcp tools` and `/tools` will report on a fully-configured install.

## Summary

| Category | Tools | Module | How to enable |
|---|---:|---|---|
| **Core built-ins** (incl. `generate_image`, `make_phone_call`, `load_skill`, `load_skill_reference`, `run_skill_script`) | 23 | `src/pincer/tools/builtin/` + `src/pincer/cli/run.py` | Always on (voice/image need their API key) |
| **Bundled skills** | 5 (progressive disclosure, no fixed tool count) | `src/pincer/skills/` (SKILL.md) | Always on (bundled) |
| **Google Workspace** | 113 | `src/pincer/integrations/google/` | `pincer google setup` |
| **Microsoft 365** | 69 | `src/ms365-mcp/ms365/` | `ms365-mcp-setup` |
| **Slack (native)** | 71 | `src/pincer/integrations/slack/` | `PINCER_SLACK_BOT_TOKEN` |
| **MCP servers (external)** | unlimited | `src/pincer/mcp/` | `pincer.toml` `[[mcp.servers]]` |
| **Custom skills** | unlimited | `<storage root>/skills/` (SKILL.md) | No install step — filesystem discovery |
| **Native tools (first-party)** | **~276** | — | — |
| **Available out of the box with popular MCP servers** | **550+** | — | — |

> **"550+"** refers to the practical total when Pincer is paired with the most common MCP servers (GitHub, Postgres, Filesystem, Notion, Linear, Stripe, etc.) plus the ~276 native Pincer tools. Pincer itself ships ~276 first-party tools; MCP multiplies that arbitrarily.

---

## Core built-ins (23)

Registered in `src/pincer/cli/run.py::_run_agent()`. These are always available.

| Tool | Approval | Description |
|---|:---:|---|
| `shell_exec` | **Yes** | Run shell commands in a subprocess (denylist + timeout, no path confinement) |
| `python_exec` | **Yes** | Execute Python code in a subprocess (timeout, no path confinement) |
| `file_read` | No | Read a file from the workspace |
| `file_write` | **Yes** | Write content to a file in the workspace |
| `file_list` | No | List files in a workspace directory |
| `browse` | No | Navigate a URL and extract text (Playwright) |
| `screenshot` | No | Screenshot a web page (Playwright) |
| `email_check` | No | Check unread emails in the inbox |
| `email_send` | **Yes** | Send an email |
| `email_search` | No | Search emails by query string |
| `email_read` | No | Read a specific email by ID |
| `email_list_folders` | No | List available mail folders |
| `email_mark` | No | Mark email read / unread / starred |
| `email_move` | No | Move email to another folder |
| `email_trash` | No | Move email to Trash |
| `email_empty_folder` | **Yes** | Empty Spam / Trash folder |
| `send_file` | No | Send a file to the current channel |
| `send_image` | No | Send an image to the current channel |
| `generate_image` | No | Generate an image via fal.ai or Gemini |
| `make_phone_call` | **Yes** | Place an outbound call via Twilio (when voice is enabled) |
| `load_skill` | No | Load a skill's full instructions by name |
| `load_skill_reference` | No | Read a file referenced by a skill, by relative path |
| `run_skill_script` | **Yes** | Run a script bundled with a skill in a sandboxed subprocess |

> **Email tools work on the calling identity's own mailbox.** Each identity adds its `primary` account in Settings (`PATCH /api/me/settings/tools.email` with `{"accounts": {"primary": {"username": …, "password": …}}}`); the tool registry injects it into every `email_*` call. The server fields (`imap_host`, `imap_port`, `smtp_host`, `smtp_port`) fall back to the company mail server an admin sets once (`PATCH /api/settings/app/tools.email`, or `PINCER_EMAIL_IMAP_HOST` / `PINCER_EMAIL_IMAP_PORT` / `PINCER_TOOLS__EMAIL__SMTP_HOST` / `PINCER_TOOLS__EMAIL__SMTP_PORT`); the username, password and sender address never do, and have no env var. The tools are always listed: an identity without a complete mailbox gets *"email_check is not configured: missing username, password. Add them in Settings."* One identity can never reach another's mailbox. The instance's own sender, `system.mail` (`PINCER_EMAIL_SMTP_HOST`, `_USERNAME`, `_PASSWORD`, …), is for Pincer's transactional mail — identity credentials and ops alerts. **Temporary, for the migration:** while an admin turns on `tools.email.use_system_mailbox` (`PATCH /api/settings/app/tools.email` with `{"use_system_mailbox": true}`, or `PINCER_TOOLS__EMAIL__USE_SYSTEM_MAILBOX=true`; off by default), an identity without a complete mailbox of its own uses the system mailbox instead: SMTP and the login from `system.mail`, the IMAP server from the app values of `tools.email` — the mailbox `PINCER_EMAIL_*` described before. A complete own mailbox always wins, the two accounts' fields are never mixed, and the switch applies without a restart to the tools, the briefing's email section and the email trigger. Only an active identity gets it: a call without an identity (an MCP export), a guest under the identity roster gate (a channel-scoped stand-in id with no profile) and a deactivated identity still get "not configured". `pincer run` logs a warning at startup while the switch is on, and again after each time an admin turns it on. See [Runtime settings](settings.md).
>
> **"Allow insecure connection" (not recommended, off by default).** Pincer connects with TLS and checks the server's certificate: implicit TLS for IMAP and for SMTP on port 465, STARTTLS on 587. (On other SMTP ports it uses STARTTLS when the server offers it, and otherwise sends unencrypted, whatever this setting says.) For a mail server that cannot do that, `imap_allow_insecure` and `smtp_allow_insecure` let it fall back, separately per protocol: first to TLS without checking the certificate, then, only if the server offers no TLS, to an unencrypted connection. The secure connection is always tried first, and only a TLS failure falls back: a refused or dropped connection, a timeout or a rejected login fails as usual. An admin sets them for every mailbox (`tools.email`, or `PINCER_TOOLS__EMAIL__IMAP_ALLOW_INSECURE` / `PINCER_TOOLS__EMAIL__SMTP_ALLOW_INSECURE`), and an identity can override them for its own, in either direction. The admin's value also applies to an identity that set its own server host: one that does not want it turns it off (or keeps it off) for its own mailbox. Pincer's own sender has its own `system.mail` → `smtp_allow_insecure` (`PINCER_SYSTEM__MAIL__SMTP_ALLOW_INSECURE`). **The risk:** someone who can intercept the connection can make TLS fail and read the password and the mail. A warning is logged once per server while a fallback is in use. IMAP STARTTLS is not supported: when the unencrypted server offers it, or does not accept logins without encryption, Pincer does not log in and asks for the server's TLS port (usually 993).
>
> File tools are confined to the workspace, `<storage root>/workspace` (default `<data_dir>/storage/workspace`), by design, with no allowlist. For a cloud storage root the bucket is the source of truth and tools work on a local cache under `<data_dir>/cache/workspace`. Chat uploads go to `workspace/uploads/`, Drive / Gmail downloads to `workspace/downloads/`, `python_exec` output to `workspace/exec_output/` and browser screenshots to `workspace/screenshots/`. `shell_exec` and `python_exec` have no path confinement (only approval and a timeout, plus a command denylist for `shell_exec`). See [Security Model](security-model.md#file-access-policy-workspace-only-by-design).

---

## Bundled skills (5)

Discovered from `src/pincer/skills/` (shipped inside the package) at startup — each is a `SKILL.md` directory (name + description + markdown instructions), not a fixed set of registered tools. The agent reads the description from the system prompt and calls `load_skill(name)` to read the rest. See the [Skills Guide](../guides/skills-guide.md).

| Skill | Purpose |
|---|---|
| `skill-authoring` | How to write a new SKILL.md skill |
| `memory-recall` | How Pincer's long-term memory works |
| `mcp-server-setup` | How to connect or expose MCP servers |
| `scheduler-briefings` | Cron scheduler and morning briefings |
| `doctor-troubleshooting` | Reading `pincer doctor` output |

---

## Google Workspace (113 tools)

Registered when the user completes `pincer google setup`. All tools are prefixed `google__`.

### Gmail (19)

`google__list_labels` · `google__list_messages` · `google__search_messages` · `google__get_message` · `google__get_thread` · `google__get_attachment` · `google__send_message` · `google__reply_to_message` · `google__reply_all` · `google__forward_message` · `google__create_draft` · `google__send_draft` · `google__trash_message` · `google__untrash_message` · `google__mark_as_read` · `google__mark_as_unread` · `google__add_label` · `google__remove_label` · `google__create_label`

### Google Calendar (12)

`google__list_calendars` · `google__list_events` · `google__get_event` · `google__search_events` · `google__check_freebusy` · `google__create_event` · `google__update_event` · `google__delete_event` · `google__move_event` · `google__accept_event` · `google__decline_event` · `google__add_google_meet`

**Overlap check.** `google__create_event`, `google__update_event` (when the time changes) and `google__move_event` write nothing when the new time overlaps a busy event on the target calendar or on another calendar the user can write to and shows in their list. The result starts with `NOT SAVED`, lists the collisions and tells the model to ask the user. Events marked free, cancelled or declined don't count, and neither does the event itself or its copies; a moved recurring series is checked occurrence by occurrence. An update that takes no new time is not checked: the same times sent again or, for a single event, only shortened. A recurring series is skipped only when its times are unchanged. If a calendar can't be read completely, the write is refused too, and the user is asked whether to go ahead without a complete check. Calling again with `allow_overlap: true` writes anyway — in chat that asks for approval, a scheduled run may not set it (see [Security model: consent flags](security-model.md#layer-2-tool-approval)). `outlook__create_event` / `outlook__update_event` do the same over every Outlook calendar the user can edit.

### Google Drive (16)

`google__list_drive_files` · `google__search_drive_files` · `google__get_file_metadata` · `google__download_file` · `google__export_google_doc` · `google__list_shared_drives` · `google__get_file_permissions` · `google__list_recent_files` · `google__list_local_files` · `google__upload_file` · `google__create_folder` · `google__move_file` · `google__rename_file` · `google__copy_file` · `google__trash_file` · `google__share_file`

### Google Docs (8)

`google__get_doc_content` · `google__get_doc_structure` · `google__create_doc` · `google__insert_text` · `google__replace_text` · `google__insert_table` · `google__update_paragraph_style` · `google__add_comment`

### Google Sheets (10)

`google__list_sheets` · `google__get_sheet_values` · `google__get_sheet_metadata` · `google__search_sheet_values` · `google__create_spreadsheet` · `google__update_sheet_values` · `google__append_sheet_values` · `google__clear_sheet_values` · `google__add_sheet` · `google__format_cells`

### Google Slides (6)

`google__list_slides` · `google__get_slide_content` · `google__create_presentation` · `google__add_slide` · `google__update_slide_text` · `google__add_image_to_slide`

### Google Tasks (8)

`google__list_task_lists` · `google__list_tasks` · `google__get_task` · `google__create_task` · `google__update_task` · `google__complete_task` · `google__delete_task` · `google__create_task_list`

### Google Contacts (7)

`google__list_contacts` · `google__search_contacts` · `google__get_contact` · `google__create_contact` · `google__update_contact` · `google__delete_contact` · `google__list_contact_groups`

### Google Meet (27)

Full Meet REST v2 surface — spaces, conference records, participants, recordings, transcripts, smart notes, event subscriptions.

`google__create_meet_space` · `google__get_meet_space` · `google__update_meet_space` · `google__end_active_conference` · `google__configure_meet_moderation` · `google__configure_meet_artifacts` · `google__add_meet_member` · `google__remove_meet_member` · `google__list_conference_records` · `google__get_conference_record` · `google__list_conference_participants` · `google__get_participant_details` · `google__list_participant_sessions` · `google__list_meet_recordings` · `google__get_meet_recording` · `google__download_meet_recording` · `google__check_recording_status` · `google__list_meet_transcripts` · `google__get_meet_transcript` · `google__list_transcript_entries` · `google__get_transcript_entry` · `google__summarize_meet_transcript` · `google__list_smart_notes` · `google__get_smart_notes` · `google__subscribe_meet_events` · `google__list_meet_subscriptions` · `google__delete_meet_subscription`

---

## Microsoft 365 (69 tools)

Available via the standalone `ms365-mcp` server. Run `ms365-mcp-setup` once to authenticate; a token is cached at `~/.pincer/ms365_mcp/default_token_cache.json` (encrypted at rest if `MS365_TOKEN_ENCRYPTION_KEY` is set, plaintext otherwise).

### Outlook Email (17) — `outlook__`

`list_mail_folders` · `list_messages` · `search_messages` · `get_message` · `get_message_attachments` · `download_attachment` · `send_message` · `reply_to_message` · `reply_all_to_message` · `forward_message` · `create_draft` · `update_draft` · `send_draft` · `move_message` · `delete_message` · `mark_as_read` · `flag_message`

### Outlook Calendar (12) — `outlook__`

`list_calendars` · `list_events` · `get_event` · `search_events` · `check_availability` · `create_event` · `update_event` · `delete_event` · `accept_event` · `decline_event` · `tentative_event` · `create_online_meeting`

### OneDrive (14) — `onedrive__`

`list_drive_items` · `search_files` · `get_file_metadata` · `download_file` · `get_file_preview` · `list_shared_with_me` · `list_recent_files` · `upload_file` · `create_folder` · `move_file` · `rename_file` · `copy_file` · `delete_file` · `share_file`

### Microsoft To Do (8) — `ms_todo__`

`list_task_lists` · `list_tasks` · `get_task` · `create_task` · `update_task` · `complete_task` · `delete_task` · `create_task_list`

### Microsoft Teams (7) — `teams__`

`list_teams` · `list_channels` · `list_channel_messages` · `get_channel_message` · `send_channel_message` · `list_chats` · `send_chat_message`

### Outlook Contacts (6) — `outlook__`

`list_contacts` · `search_contacts` · `get_contact` · `create_contact` · `update_contact` · `delete_contact`

### OneNote (5) — `onenote__`

`list_notebooks` · `list_sections` · `list_pages` · `get_page_content` · `create_page`

---

## Slack (native, 71 tools)

Registered when `PINCER_SLACK_BOT_TOKEN` (and optionally `PINCER_SLACK_USER_TOKEN`) are set. All tools are prefixed `slack__`.

### Messages (18)

`get_channel_history` · `get_thread_replies` · `get_message_permalink` · `post_message` · `post_threaded_reply` · `post_ephemeral` · `update_message` · `delete_message` · `schedule_message` · `list_scheduled_messages` · `delete_scheduled_message` · `post_message_with_blocks` · `share_message` · `post_dm` · `post_broadcast_reply` · `get_unread_messages` · `mark_channel_read` · `summarize_channel`

### Channels & DMs (16)

`list_channels` · `get_channel_info` · `list_channel_members` · `create_channel` · `archive_channel` · `unarchive_channel` · `rename_channel` · `set_channel_topic` · `set_channel_purpose` · `join_channel` · `leave_channel` · `invite_to_channel` · `kick_from_channel` · `open_dm` · `open_group_dm` · `list_dm_conversations`

### Users & Groups (10)

`list_users` · `get_user_info` · `get_user_by_email` · `set_user_status` · `get_user_presence` · `list_user_groups` · `get_user_group_members` · `create_user_group` · `update_user_group` · `disable_user_group`

### Files (10)

`list_files` · `get_file_info` · `download_file` · `upload_file` · `share_file` · `delete_file` · `list_remote_files` · `add_remote_file` · `update_remote_file` · `remove_remote_file`

### Reactions & Emoji (5)

`add_reaction` · `remove_reaction` · `get_message_reactions` · `list_reactions` · `list_emoji`

### Pins, Bookmarks, Reminders, Search (12)

`pin_message` · `unpin_message` · `list_pins` · `add_bookmark` · `list_bookmarks` · `remove_bookmark` · `create_reminder` · `list_reminders` · `complete_reminder` · `delete_reminder` · `search_messages` (user token) · `search_files` (user token)

---

## MCP — External Tool Servers (unlimited)

Pincer is a full **MCP 1.x client** and **MCP OAuth 2.0 server**. Connect any MCP-compliant server and its tools appear in the agent with a `serverName__` prefix (configurable).

### Manage MCP tools

```bash
pincer mcp list                          # connected servers + status
pincer mcp tools                         # every MCP tool registered
pincer mcp test <server>                 # smoke-test a server
pincer mcp call <server> <tool> --arg v  # call a specific tool
```

### Popular MCP servers you can plug in

| Package | Tools (approx.) | Use case |
|---|---:|---|
| `@modelcontextprotocol/server-github` | ~35 | Issues, PRs, repos, files |
| `@modelcontextprotocol/server-filesystem` | ~12 | Local filesystem |
| `@modelcontextprotocol/server-postgres` | ~5 | Postgres queries |
| `@modelcontextprotocol/server-brave-search` | ~2 | Web search |
| `@modelcontextprotocol/server-puppeteer` | ~7 | Headless browser |
| `@modelcontextprotocol/server-slack` | ~10 | Community Slack server |
| `notion-mcp` | ~20 | Notion database ops |
| `linear-mcp` | ~15 | Linear issues, cycles, projects |
| `stripe-mcp` | ~25 | Payments, customers, subscriptions |
| `sentry-mcp` | ~10 | Error tracking |

> Install any server via `pincer.toml`:
>
> ```toml
> [[mcp.servers]]
> name = "github"
> command = "npx"
> args = ["-y", "@modelcontextprotocol/server-github"]
> env = { GITHUB_PERSONAL_ACCESS_TOKEN = "ghp_..." }
> ```

### OAuth 2.0 server

Pincer exposes its **own** tools to MCP clients via an embedded OAuth 2.0 Authorization Server — RFC 8414 metadata, PKCE, JWT, scope enforcement. See `docs/mcp-guide.md`.

---

## Custom skills (unlimited)

Any directory containing a `SKILL.md` file under `src/pincer/skills/` (bundled, shipped inside the package) or the user skills dir (`skills_dir`, default `<storage root>/skills/`) is discovered at startup — no install step, no CLI. Any script a skill ships runs via `run_skill_script` in a subprocess sandbox (resource limits + best-effort network domain allowlisting — see [Security Model](security-model.md)) and is approval-gated whenever an approval callback is configured. See the [Skills Guide](../guides/skills-guide.md).

---

## Tool filtering & cost control

With 300+ tools registered, LLM tool selection can degrade. Pincer protects against this with:

- **Tool groups** — enable only the tools you need per channel via `pincer.toml`
- **Per-tool approval prompts** — destructive tools require ✅ in chat
- **Warning at >100 MCP tools** — `pincer run` warns if a single MCP server registers too many tools
- **Daily budget cap** — `PINCER_DAILY_BUDGET_USD` stops spend regardless of tool count
- **Audit log** — every tool call captured in JSONL at `~/.pincer/audit.log`

---

## Verifying your install

```bash
pincer doctor         # 40+ checks, including tool registry integrity
pincer mcp tools      # list every MCP tool currently registered
```

In a chat session, send `/tools` to list every tool available in the current context.
