# Voice Calling

Pincer can make and receive phone calls on your behalf using Twilio. Text your agent "Call the dentist and reschedule my appointment" — it actually dials the number and talks.

> **Version:** 0.7.2 (Sprint 7). Requires Twilio account.

---

## How It Works

```mermaid
sequenceDiagram
    participant U as You (Telegram/WhatsApp)
    participant P as Pincer Agent
    participant T as Twilio
    participant R as Recipient Phone
    participant S as STT (Deepgram)
    participant L as LLM (Claude)
    participant V as TTS (ElevenLabs)

    U->>P: "Call Dr. Mueller at +49123456 and reschedule"
    P->>U: "I'll call Dr. Mueller to reschedule. Proceed?"
    U->>P: "Yes"
    P->>T: Initiate outbound call to +49123456
    T->>R: Phone rings
    R->>T: Picks up
    T->>P: WebSocket media stream connected
    
    loop Conversation
        R->>T: Speech audio
        T->>P: Audio stream
        P->>S: Audio → text
        S->>P: Transcription
        P->>L: "Recipient said: ... | Goal: reschedule appointment"
        L->>P: Agent response text
        P->>V: Text → speech
        V->>P: Audio
        P->>T: Audio stream
        T->>R: Agent speaks
    end
    
    T->>P: Call ended
    P->>U: "Done! Rescheduled to Thursday 3pm. Here's the transcript."
```

---

## Architecture

The voice system runs as a new channel alongside Telegram, WhatsApp, and Discord:

```
PSTN Caller / Outbound Target
        │
   Twilio Voice Platform
   ├─ TwiML Server (FastAPI routes)    ← /voice/webhook, /voice/status
   ├─ ConversationRelay (Phase 1)      ← Twilio handles STT/TTS, text webhook
   └─ Media Streams WS (Phase 2)       ← Raw mu-law audio, custom STT/TTS
        │
   Voice Gateway
   ├─ STT Engine (Deepgram)            ← Streaming transcription, μ-law 8 kHz straight through
   ├─ TTS Engine (ElevenLabs)          ← Streaming synthesis
   └─ Barge-in detection               ← caller words during agent playout (Media Streams)
        │
   Voice Agent Brain
   ├─ Call State Machine               ← greeting → intent → verify → execute → confirm → end
   ├─ Safety Gates                     ← Mandatory confirmation before actions
   ├─ PII Guard                        ← Mask sensitive data in transcripts
   └─ Transcript Logger                ← Real-time logging + post-call summary
        │
   Existing Pincer Core
   ├─ Agent (ReAct loop)
   ├─ Memory Store
   ├─ Tool Registry (25+ tools)
   └─ Channel Router
```

### Two-Phase Engine

| Aspect | ConversationRelay (Phase 1) | Media Streams (Phase 2) |
|--------|----------------------------|------------------------|
| Complexity | Low — text in/out | High — raw audio |
| Latency | ~2-3s | ~0.8-1.5s |
| Voice quality | Twilio default | ElevenLabs custom voices |
| Barge-in | Twilio stops playback; we cancel the turn | Deepgram VAD / words during playout (`PINCER_VOICE_BARGE_IN_TRIGGER`) |
| Dependencies | twilio only | twilio + deepgram + elevenlabs |

Set `PINCER_VOICE_ENGINE=conversation_relay` (default) or `PINCER_VOICE_ENGINE=media_streams`.

### Engine decision & latency baseline (Sprint 1)

Per-call latency is instrumented in `pincer/voice/metrics.py` and logged at call end
(`Call latency [CAxxx]: {...}`). Three numbers matter:

| Metric | Definition | Target |
|---|---|---|
| Time-to-first-agent-word | call start → first `send_speech` | < 2s |
| Per-turn round trip | caller utterance received → agent speech starts | < 1.5s mean |
| Barge-in reaction | speech onset during TTS → TTS stopped | < 500ms |

**Measurement procedure** (repeat per engine, ≥ 5 calls each, same network/region):

1. Set `PINCER_VOICE_ENGINE`, run `PINCER_LOG_LEVEL=DEBUG pincer run`.
2. Place calls to a real mobile; hold a ~10-turn conversation; interrupt the agent
   at least twice per call.
3. Collect the `Call latency` log lines; average per engine.
4. Record the numbers in the table below and set the production default accordingly.

**Decision record (DACH production default):**

| Engine | TTFW | Mean turn RTT | Barge-in | Measured on |
|---|---|---|---|---|
| conversation_relay | _pending live measurement_ | _pending_ | _pending_ | — |
| media_streams | _pending live measurement_ | _pending_ | _pending_ | — |

Provisional default: `conversation_relay` (fewest moving parts, no extra provider
keys). Revisit after the live measurement — if media_streams meets its documented
~0.8–1.5s turn latency with stable Deepgram/ElevenLabs EU connectivity, it becomes
the DACH default. The barge-in reaction is only measured on media_streams, where we
detect it (Deepgram `SpeechStarted`, or caller words with
`PINCER_VOICE_BARGE_IN_TRIGGER=interim`, while our audio is still playing) and clear Twilio's buffer ourselves; it includes Deepgram's interim
latency and is unmeasured on a live line. ConversationRelay barge-in is
Twilio-controlled; we only cancel the turn behind it.

### Call language (Sprint 2: English default, German)

Language is a **parameter of the call**, not a global setting: `make_phone_call(..., language="de")`
produces a call that is German end-to-end — greeting, conversation, confirmations, error
recovery, timeout exits, and the consent announcement. The text agent infers it from the
user's command ("Ruf beim Zahnarzt an…" → `language="de"`); English is the default.

| Variable | Default | Purpose |
|---|---|---|
| `PINCER_VOICE_DEFAULT_LANGUAGE` | `en` | Fallback call language |
| `PINCER_VOICE_SUPPORTED_LANGUAGES` | `en,de,uk` | Languages a call can start in or switch to |
| `PINCER_VOICE_DE_FORMALITY` | `sie` | German register (Sie-Form default; `du` for informal) |
| `PINCER_ELEVENLABS_VOICE_ID_EN` / `_DE` / `_UK` | — | Per-language TTS voices (fallback: `PINCER_ELEVENLABS_VOICE_ID`) |

A caller can switch languages during the call ("Can we speak Ukrainian?"). The model starts its
reply with `[SWITCH_LANGUAGE:uk]` and `language_guard` moves the call, STT and TTS to the new
language. The call prompt offers exactly the languages in `PINCER_VOICE_SUPPORTED_LANGUAGES`.
When a caller asks for a language not in that list, the call names it and the languages it can continue in:
"I'm sorry, Ukrainian isn't available on this phone line. I can continue in English or German."
An inbound call from a registered user (a confirmed phone of an identity) starts in the
user's stored preferred language (set at onboarding or with the chat tool
`set_preferred_language`), when that language is supported. A receptionist line uses its
profile's language.

Plumbing per engine: ConversationRelay gets per-call `language`/`voice` TwiML attributes
(`de-DE`, plus the language-resolved ElevenLabs voice when one is configured — Sprint 4);
Media Streams runs Deepgram Nova-2 `de` with more generous endpointing (400ms /
utterance-end 1200ms — German compound words and verb-final clauses pause differently),
and ElevenLabs speaks with the German voice on the multilingual `eleven_flash_v2_5` model. All prompts live in `pincer/voice/prompts/{en,de}.py` (`get_prompt(key, lang)`,
English fallback). German comprehension helpers (`pincer/voice/nlu_de.py`) parse relative
dates/times deterministically ("um halb drei" = 14:30, "in acht Tagen" = one week,
"nächste Woche Dienstag") and render dates for TTS ("Dienstag, der achtzehnte August um
vierzehn Uhr dreißig") — raw ISO strings must never reach TTS. German yes/no variants
("ja", "genau", "passt" / "nein", "lieber nicht", "passt nicht") resolve VERIFY.

### German ASR quality spike (T2.5 — run before relying on German media_streams)

Do this in the first days of German rollout; it gates the STT provider decision.

1. **Setup**: `PINCER_VOICE_ENGINE=media_streams`, `language="de"` calls over real 8kHz telephony.
2. **10 test calls**, varied speakers, at least one dialect speaker (e.g. Bavarian/Swabian).
3. Each call reads a fixed phrase set — the phrases that matter commercially:
   - Dates: "Dienstag, der achtzehnte August", "am dritten März", "übermorgen um halb drei"
   - Times: "vierzehn Uhr dreißig", "Viertel vor fünf", "dreiviertel vier"
   - Names: "Müller-Lüdenscheidt", "Schmidt", "Yilmaz", "Przybilla"
   - Phone numbers: "null eins sieben sechs — zwölf, vierunddreißig, sechsundfünfzig"
4. **Measure WER** on the transcripts (Levenshtein word distance / reference words); record
   per-category WER in the table below.
5. **Decision rule**: dates/times/numbers WER > 10% or names WER > 20% → evaluate Google STT
   (de) behind the existing `STTProvider` abstraction (`voice/stt.py`) before continuing.

| Category | Deepgram nova-2 `de` WER | Notes |
|---|---|---|
| Dates | _pending live spike_ | |
| Times | _pending_ | |
| Names | _pending_ | |
| Phone numbers | _pending_ | |

### Post-call intelligence (Sprint 3)

After every terminated call — including voicemail, busy, and no-answer — the initiating
user receives a report on their originating channel, **in the language of their command**:

```
✅ Anruf bei Dr. Müller beendet (2:40 Min) — erfolgreich
Ergebnis: Rezept wird morgen zur Abholung bereitgelegt.
Besprochen: …
Zusagen: Gegenseite: Praxis ruft bei Rückfragen zurück
➡️ Soll ich das übernehmen: den Rückruf-Termin in deinen Kalender eintragen? Antworte einfach mit Ja.
📄 Vollständiges Transkript: /transcript CA1234
```

The pipeline (`pincer/voice/postcall.py`): one grounded LLM pass over the transcript +
action log (`pincer/voice/outcome.py`) extracts outcome / key facts / commitments /
follow-up suggestions. Grounding is enforced twice — the extraction prompt forbids
inference, and a mechanical filter drops facts whose content doesn't appear in the
transcript. The structured outcome is stored as a `call_actions` row (`action_type=outcome`)
for audit; extraction failure never blocks the report (basic summary fallback).

- **Memory**: key facts, commitments, and follow-up drafts land in cross-channel memory
  (category `voice_call`, tags `source:voice_call`, `call:<sid>`), so "What did Dr. Müller's
  office say last week?" works from any channel. If retention purges the transcript, the
  notes keep the fact — only the raw transcript reference goes stale.
- **Follow-ups**: suggestions are *proposals* in the report; when the user answers, execution
  runs through the normal agent loop, tool registry, and approval gates — denial leaves no
  side effects. `PINCER_VOICE_AUTO_FOLLOWUP` (default `false`) is reserved for later.
- **Transcript on demand**: the `get_call_transcript` tool ("show me the transcript of the
  last call", `/transcript CAxxx`) returns the persisted transcript, PII-masked.

The report also goes into the chat session that asked for the call, for `make_phone_call` and
`schedule_appointment_call` alike, and web chat reads it from `GET /api/chat/call-reports`.
An appointment call nobody answers is redialled (`PINCER_VOICE_RETRY_ATTEMPTS`,
`PINCER_VOICE_RETRY_DELAY_MIN`), and every redial is a new call with its own report:

- `first_call_sid` is the first dial's SID, the same on every report of the booking.
- `redial_at` is when the next attempt is due; `null` means no further report is expected. It is best
  effort: pending redials are kept in memory, so a restart drops them. The field turns `null` once the
  attempt could no longer be ringing or talking (`PINCER_VOICE_MAX_CALL_DURATION` plus 10 minutes).
- A redial that failed before it became a call (quiet hours, daily limit, a Twilio error) is reported
  under an id of its own instead of a Twilio SID, and counts as an unreachable booking. Its outcome is
  `failed`, or Twilio's status (`busy`, `no-answer`) for a call that was over before Twilio confirmed it.

### Live-PSTN release checklist (5 manual calls)

CI runs the simulated 10-scenario suite in `tests/voice_harness/`. Before a
release, additionally sign off these five manual calls from the production number:

1. **Happy path** — outbound call, callee confirms the task; user receives Dialing → Connected → ended-with-outcome messages; transcript shows the task pursued.
2. **Voicemail** — call a number that goes to voicemail; AMD hangs up and the user is told "voicemail detected" (agent must not converse with the greeting).
3. **No answer / busy** — user receives the final status; no stuck call in `/api/apps/twilio/health`.
4. **Mid-call hangup** — callee hangs up mid-sentence; cleanup runs, user gets the final status within seconds.
5. **Barge-in** — interrupt the agent mid-sentence twice; it stops speaking promptly (< 500ms subjective on media_streams) and picks up your input.

---

## Setup

### 1. Install Voice Dependencies

```bash
uv pip install 'pincer-agent[voice]'
```

### 2. Get a Twilio Account

1. Sign up at [twilio.com](https://www.twilio.com)
2. Get a phone number with voice capabilities
3. Note your Account SID and Auth Token

### 3. Configure Pincer

```env
PINCER_VOICE_ENABLED=true
PINCER_TWILIO_ACCOUNT_SID=ACxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
PINCER_TWILIO_AUTH_TOKEN=your-auth-token
PINCER_TWILIO_PHONE_NUMBER=+1234567890
PINCER_VOICE_WEBHOOK_BASE_URL=https://pincer.yourdomain.com
```

### 4. Configure STT/TTS Providers (Phase 2 only)

```env
PINCER_VOICE_ENGINE=media_streams
PINCER_DEEPGRAM_API_KEY=your-deepgram-key
PINCER_ELEVENLABS_API_KEY=your-elevenlabs-key
PINCER_ELEVENLABS_VOICE_ID=your-voice-id    # Optional: specific voice
```

### 5. Set Up Webhook URL

Twilio needs to reach your Pincer instance via HTTPS. Configure your phone number's Voice webhook to:

```
https://pincer.yourdomain.com/api/apps/twilio/webhook
```

**Local development / no public IP:** Pincer has a built-in ngrok integration that opens a tunnel automatically on startup — no manual `ngrok` command needed. See [Local Tunnel (ngrok)](../getting-started/local-tunnel.md) for the full setup, including static domain configuration and the exact Twilio console steps.

### 6. Verify Setup

```bash
pincer doctor
```

The doctor checks Twilio credentials, webhook URL, and recording consent configuration.

---

## Text-Initiated Outbound Calls (Minimal Setup)

If you only want the agent to place calls when you text "Call my dentist" (and do not need inbound calls), use this minimal setup:

**Required:**

- `PINCER_VOICE_OUTBOUND_ENABLED=true`
- `PINCER_TWILIO_ACCOUNT_SID=AC...`
- `PINCER_TWILIO_AUTH_TOKEN=...`
- `PINCER_TWILIO_PHONE_NUMBER=+1...`
- `PINCER_VOICE_WEBHOOK_BASE_URL=https://your-ngrok-or-domain` (public HTTPS URL)
- `uv pip install 'pincer-agent[voice]'`

**Optional:** `PINCER_VOICE_ENABLED=true` — only needed if you want users to call your Twilio number directly (inbound).

**Approval:** The `make_phone_call` tool requires approval on Telegram (you must confirm before the call is placed). On WhatsApp and Discord, it auto-approves.

---

## Usage

### Inbound Calls

Call your Twilio phone number. The agent:
1. Plays a consent announcement (if enabled)
2. Greets the caller
3. Handles the conversation using tools and memory
4. Sends a post-call summary to your preferred text channel

### Outbound Calls

Text your agent on any channel:

```
Call +49 176 12345678 and ask about my prescription refill
```

The agent will:
1. Validate the phone number
2. Ask for your confirmation before dialing
3. Place the call via Twilio
4. Navigate IVR menus if needed
5. Conduct the conversation based on your instructions
6. Report back with a summary and transcript

**Call briefing.** `purpose` (and the optional `instructions`) are not just
labels: they are injected into the live-call system prompt as a localized
*CALL BRIEFING* block (`CALL_BRIEF` in `voice/prompts/{en,de,uk}.py`). The
agent opens the call by introducing itself and explaining, in its own words,
why it is calling, then works towards the briefing's goal — it never reads
the briefing verbatim and shares only what the other party needs to know.
`target_name` (dashboard "Name" field / `make_phone_call(target_name=...)`)
lets it address the callee by name. Inbound calls have no briefing.

### Ending the call

Calls end the way a human agent ends them, not by timeout:

- The model closes the conversation with a short farewell and the token
  `[END_CALL]` (stripped before TTS, same mechanism as `[SWITCH_LANGUAGE:xx]`).
  Pincer lets the farewell play (estimated from its length), waits
  `PINCER_VOICE_HANGUP_GRACE_S` (default 2 s) and hangs up.
- A farewell from the other party ("okay thanks, bye", "Tschüss", "До побачення")
  is detected deterministically per language. After the agent has already said
  goodbye it is a **mutual goodbye** — hang up after the grace window, no further
  LLM turn. Said first, the next agent turn is a one-sentence goodbye that
  carries the token (and the call ends even if the model forgets it).
- Anything meaningful said during the grace window ("bye — oh wait, one more
  thing") cancels the hangup and the conversation continues.
- The inbound receptionist line keeps its own deterministic endings.

### Call briefing — the purpose is the goal, not a script

Every outbound call carries a **briefing**: the task the user typed, verbatim.
It is not optional — the agent opens the call with it and works towards it —
but it is not a fence either: the conversation may wander, and the agent
follows it.

**Validated at the door.** `make_phone_call`, `POST /api/voice/calls`,
`POST /api/voice/schedule` and the retry scheduler all run the same
`voice/briefing.py::validate_task`. A purpose under 10 characters is refused
with *"Purpose too short — tell the agent concretely what to do on this call."*
(422 from the API, `Error: …` from the tool) and **no call is placed**. There
is no such thing as an outbound call without a task.

**Registered before the dial.** The briefed call state is created *before*
`calls.create()`, parked under a temporary key, and re-keyed to the real
CallSid when Twilio answers. This closes a race that silently broke the
product promise: Twilio can open the ConversationRelay socket before
`calls.create()` returns, and the setup handler that found no state used to
invent a fresh **inbound** one — a generic assistant persona on a call the user
had given a task to, with the briefed state orphaned and nothing logged.

A `setup` that still arrives first waits up to 3 s for the registration, then
falls back to the status record. If the briefing cannot be found at all and
Twilio says the call is `outbound-api`, **the call is terminated** with
`failure_code=briefing_lost` and the user gets the standard failure report. An
unbriefed outbound call is never improvised.

**In the prompt.** `voice/prompt_assembly.py` is the single assembly
function for live-call system prompts — the chat-tool path and the dashboard
path go through it, and a test asserts both produce byte-identical prompts for
identical input. The task renders directly **after the persona and before every
other rule**, as:

```
REASON AND GOAL OF THIS CALL:
{the user's text, verbatim}
How to run the conversation:
- State the reason for your call in your FIRST sentence after the greeting
  and work towards the goal.
- The conversation comes before the script: if the other party brings up
  something else, engage with it naturally … return to the goal when there
  is a natural opening.
- If they clearly do not want to deal with the matter now, accept that,
  agree on a next step and say goodbye warmly. Never insist.
- …
```

An earlier version rendered this as a *binding* task ("never offer unrelated
help", "anything not covered → check with the owner"). That fixed calls that
ignored their purpose, but over-corrected: a callee who changed the subject
was deflected straight back to the task. Once the callee speaks, an outbound
call runs in the `FREEFORM` phase, whose instruction is conversation-first;
inbound calls still go through `INTENT_CAPTURE`. A user who wants a call kept
strictly on topic says so in the instructions, which render under the brief.

Each call has its own LLM session (`voice:<call_sid>`), so earlier or
concurrent calls with the same number never replay into this one. Continuity across calls comes from the
thread context block (below), not raw history.

The persona itself also forbids capability talk ("MUST NOT enumerate
features…"), so even a degraded call does not turn into a feature tour. The
TwiML `welcomeGreeting` stays short and generic — the task is stated by the
briefed model on the first turn, never by a static template, so a broken
briefing shows up immediately instead of being papered over.

**Verifiable after the fact.** Each briefed dial logs
`BRIEFING_BOUND call=<sid> chars=<n> source=<s>`; the briefing is persisted
verbatim in `voice_calls.briefing_json` and served at
`GET /api/voice/calls/{sid}` as `briefing`; `GET /api/voice/active` carries
`briefing_task_preview`; and the transcript's first line is
`[BRIEFING] <first 200 chars>`. After the call, a cheap keyword check asks
whether the agent's first three turns referenced the task — if not, it logs
`briefing_adherence_low` and counts it on `pincer.voice.briefing.adherence`.
That check never blocks anything; it is the smoke detector for this whole
mechanism regressing again.

### Call Transfer

A live call is handed to a human by redirecting it into `<Dial>`
(`VoiceEngine.transfer_call`). The receptionist passes an `action` URL, so a
busy or unanswered target falls back to message-taking instead of dropping the
caller. Conference-based warm transfer (patching you into a call the agent
placed) is not implemented.

---

## Call State Machine

Every call follows a deterministic flow:

| Phase | Purpose | Timeout |
|-------|---------|---------|
| RINGING | Call connecting | 30s |
| GREETING | Agent introduces itself | 15s |
| INTENT_CAPTURE | Understand caller's request | 120s |
| FREEFORM | Open conversation (Q&A) | 300s |
| VERIFY | Confirm details before action | 60s |
| EXECUTE | Perform tool call | 30s |
| CONFIRM | Report result | 30s |
| ERROR_RECOVERY | Handle failures gracefully | 30s |
| ENDING | Summarize + goodbye | 15s |

Every tool execution MUST pass through VERIFY first — no silent actions.

---

## Safety & Compliance

### Recording Consent

```env
PINCER_VOICE_RECORDING_ENABLED=true
PINCER_VOICE_CONSENT_MODE=one_party    # one_party | two_party | none
```

When enabled, every call begins with a consent announcement. Two-party consent states (California, etc.) get stricter announcements requiring explicit agreement.

### Confirmation Gates

All consequential actions require verbal confirmation:

| Action | Confirmation Pattern |
|--------|---------------------|
| Spending money | "This will cost $X. Should I go ahead?" |
| Scheduling | "I'll book [date/time]. Confirm?" |
| Sending messages | "I'll send [summary] to [recipient]. OK?" |
| Sharing data | "They're asking for your [data]. Share?" |
| Cancellations | "This will cancel [item]. Are you sure?" |

### Tool approval modes (Sprint 11: in-call tool execution)

During a live call the agent can execute an **explicitly allowlisted** set of
tools. The allowlist is a tier table in `src/pincer/voice/tool_policy.py`
(`TIERS`) — the single source of truth; anything not listed is excluded:

| Tier | Tools | Behaviour |
|------|-------|-----------|
| **R** read-only | `google__list_events`, `google__check_freebusy`, `contact_lookup`, `call_memory_search` (the owner's memory, outbound only), `business_profile_lookup`, `websearch__search` (not for guests by default, see below) | Runs instantly in every mode, from any phase; a slow read gets a spoken filler first |
| **W** reversible writes | `google__create_event`, `google__update_event`, `send_owner_message`, `memory_note` | Approved per caller (below); counted against `PINCER_VOICE_MAX_WRITES_PER_CALL` |
| **X** never on a call | `email_send`, `google__delete_event`, `make_phone_call`, `schedule_appointment_call`, `file_*`, `config_*`, `memory_dump`, `do_not_call_*`, **and every unlisted tool** | Not callable — its schema is never passed to the model. No setting can change this. |

#### Calendar overlaps on a call

`google__create_event` and `google__update_event` refuse a time that overlaps
busy events on the owner's calendars (`NOT SAVED`; see
[Tools: overlap check](tools.md#google-calendar-12)). On a call:

- A refused write is not a write: it does not use up
  `PINCER_VOICE_MAX_WRITES_PER_CALL`, the caller's spoken yes does not carry
  over to another time, and the caller hears when the other appointment is —
  never its title.
- Only the owner may accept an overlap (`allow_overlap`), and on a call you
  placed it always goes to your approval card, which says the booking overlaps,
  even when calendar writes otherwise run unattended. For anyone else the gate
  denies it (`consent_needs_owner`).
- If the calendars could not be fully checked, nothing is booked, the caller is
  told so, and the booking becomes a follow-up (`calendar_unchecked`).
- The receptionist offers the next free slot when the tool refuses one its own
  free/busy re-check passed (an event on another of the owner's calendars, or a
  failed re-check).
- **Exception:** an appointment call books the agreed slot even if it has become
  busy since it was offered, without asking you first. The other party has
  already been told the appointment stands, so leaving it out of your calendar
  would turn a visible double-booking into a missed appointment. The post-call
  report names the events it overlaps so you can move one.

#### Email addresses said on a call

Addresses are parsed from speech in German and English: "at"/"ät", "dot"/"Punkt",
"underscore"/"Unterstrich", single letters, spelling alphabets ("M wie Martha",
"B as in Bravo"), double letters, and numbers. An address may be spelled over
several turns. Ukrainian covers the symbol words only.

- **Nothing is sent to an address nobody confirmed.** Before `google__create_event`
  invites someone, the address is read back letter by letter, and only a plain
  yes counts. "Yes, but with ue" is a correction and leads to a new read-back.
  So does a yes spoken over a read-back that was cut off. An unclear reply
  ("mhm") is asked once more. After two failed tries the appointment can only be
  booked without that invitee.
- Addresses in the task you placed the call with are not read back: those in its
  purpose or instructions, and the attendees of a scheduled appointment call. In
  chat the assistant words that task, so check the addresses in the approval
  prompt for the call. Addresses the agent finds in memory or earlier calls
  while it is on the phone are read back.
- The caller's yes covers the spelling. Whether the write itself may run is still
  decided as described below, by the caller, your policy or your approval card.
- Doubts are asked about, not guessed: "müller" is `mueller` or `muller`, and
  "john smith" may be one word or have a dot.
- The report lists the address and whether it was confirmed. Follow-up drafts
  never contain an unconfirmed address, so a plain "yes" in chat cannot send to it.

#### Registered users and guests

At call start Pincer looks up the other party's number — the caller on an
inbound call, the callee on an outbound one — among the **confirmed phones**
of the identities. Phones are confirmed by listing them in the identity
config:

```toml
[identity.johndoe]
phones = ["+4915112345678"]
```

| Caller | Tool scope on a generic call | Tier W approval |
|--------|------------------------------|-----------------|
| **Registered user** (confirmed phone) | Every Tier R/W tool | The standard tool approval policy (`PINCER_APPROVAL_POLICY`): a tool that needs approval is confirmed out loud, anything else runs directly. Under the default `critical` mode, calendar writes run at once; `send_owner_message` is confirmed. |
| **Guest** (any other number, or a failed lookup) | All reads except web search, plus `send_owner_message` and `memory_note` — or, when `PINCER_VOICE_GUESTS_TOOLS_ALLOWED` is set, exactly the R/W tools it lists (it replaces the default set, so list the reads guests need too) (`google__*` patterns allowed; Tier X never matches). Inbound guests never get `call_memory_search`. | Always out loud |

#### Calls you placed: the agent acts for you

On an outbound call you asked for (`make_phone_call` from a chat, a call
you scheduled, or any generic outbound call placed by a known Pincer
identity), the agent works **on your authority**, whoever answers. The restaurant you order a pizza from is
a guest on the line, but it is never asked to approve what the agent does for
you:

| | Behaviour on a call you placed |
|---|---|
| **Scope** | Whoever answers, registered user or guest: all reads except web search, `send_owner_message` and `memory_note`, **plus the tools you granted for this call** (`allow_tools`, below). Another registered user answering does not get the full R/W scope here, since the tools act for you, not for them; only when the agent calls your own confirmed phone (you answer) do you get the full scope. `PINCER_VOICE_GUESTS_TOOLS_ALLOWED` does not apply. |
| **Approval** | Never the callee. `send_owner_message` runs at once (it goes to you). Every other write follows your approval policy (`PINCER_APPROVAL_POLICY`): it runs directly when the policy allows it, and is disclosed in the post-call report; otherwise you get the in-call approval card. If you don't answer the card in time, the action is deferred to a follow-up. |
| **Results** | Mid-call messages reach your channel and are also added, quoted and labelled as relayed, to the chat that asked for the call. Notes go into your memory under your identity (`call:`, `thread:` and `session:` tags), where your chat recall finds them. `call_memory_search` reads only your memory. |

`make_phone_call(..., allow_tools=[...])` grants extra Tier R/W tools for that
one call, for example `["google__create_event"]` to book the delivery slot in
your calendar, or `["websearch__search"]`. Grants are exact tool names:
patterns such as `*` or `google__*` are rejected, as is a value that is not a
list of names. A Tier X, unknown or MCP-only name is rejected
with an error before anything is dialled, and so is a tool this setup does
not have (granting `google__create_event` without Google Calendar connected),
so the agent never believes a call can do something it cannot. Grants never apply to inbound calls, appointment
calls or the receptionist, and the write budget still applies.

Owner authority needs a real Pincer identity. Calls placed by a shared
surface — the public website demo, the dashboard, the canary — or with no
identity at all stay on the callee's authority (the rules above), keep
nothing in owner memory, and refuse `allow_tools`: one demo visitor's call
can never read what another visitor's call noted.

Inbound calls, appointment calls and the receptionist are unaffected: there
the rules above (registered user / guest) decide.

With no `phones` configured, everyone on a call is a guest, and on a generic
call the agent cannot create calendar events unless you granted them. Startup logs a warning and
`pincer doctor` reports it (`voice_registered_phones`).

Appointment calls (`schedule_appointment_call`) and the inbound receptionist
keep their own fixed tool sets whoever is on the line. The receptionist's
bookings follow `PINCER_RECEPTIONIST_BOOKING_APPROVAL`.

Web search (`websearch__search`, needs the `websearch` MCP server connected)
is a read that guests don't get by default: a registered user has it, a guest
only when `PINCER_VOICE_GUESTS_TOOLS_ALLOWED` lists it (by name or a pattern
such as `websearch__*`). Appointment calls and the receptionist never get it.
It runs without approval — the server's chat-side `approval_required` does not
apply in a call, where the tier table is the authority — and the model hears
the top two snippets as "According to <site>: …" (the page title only when a
snippet is empty), then "These snippets carry no date, current figures may
differ": the search server returns no publication date, so the result carries
a source but no freshness. Output the MCP bridge flags as possible prompt
injection is dropped, not passed on. If the search times out or fails, the
caller hears "I can't find that out right now" and nothing is queued for after
the call.

The system prompt follows the call's tool set: tool hints and the
connected-MCP-server list name only the tools the call actually offers, so a
model is never told about a tool it cannot call. When nothing fits a request,
the call rules tell it to say so in one sentence and offer to note it or pass
it on. A turn that repeats a tool call it already made (same name, same
arguments) gets "already called" back instead of a second run, and the call's
actions log it as denied with `repeated_call`; after two repeats the turn ends
with a short "I can't find that out right now".

An **inbound** call from a confirmed phone belongs to that identity: its call
row, transcript, memory and threads. An outbound call stays with the user who
placed it, even when the callee is registered. A call on a thread that already
has an owner writes its memory notes to that owner (see
[call threads](#call-threads-sprint-13)). A registered user's write that
ran without confirmation is listed in the post-call report under "Executed
autonomously during the call:".

!!! warning "Caller ID can be spoofed"
    On an inbound call, a confirmed phone grants the full R/W scope to whoever
    presents that number. Tier X, the per-call scope and the write budget still
    hold. Only list numbers you are prepared to trust that far.

**Spoken confirmation** ("Just to confirm: I would now create the
appointment … Is that right?"): the yes/no is parsed deterministically; a
YES authorizes exactly those arguments (fingerprinted) and expires after two
turns. The model never asks for confirmation itself — it calls the tool and
the gate asks when needed. A calendar create made on a call carries an
idempotency key derived from the call and the action, so a repeated yes or a
retried turn finds the event instead of booking it twice.

**Owner approval (`user`)**, only for receptionist bookings with
`PINCER_RECEPTIONIST_BOOKING_APPROVAL=user`: "One moment please, I'm just
checking that with my colleague." + a reassurance every 8 s; **you** decide
on your own channel — Telegram inline card `[✅ Erlauben] [❌ Ablehnen]` or
`POST /api/voice/approvals/:id`. Denied → spoken decline; no answer within
`PINCER_VOICE_APPROVAL_TIMEOUT_S` → "I'll sort that out afterwards" and a
post-call follow-up; callee hangs up → card edited to "call ended", nothing
runs.

!!! note "Removed settings"
    `PINCER_VOICE_TOOL_APPROVAL`, `PINCER_VOICE_TOOL_APPROVAL_OVERRIDES` and
    `PINCER_VOICE_TOOLS_EXTRA` no longer exist (#299). `pincer doctor` warns
    when one is still set.

Tool results never reach the voice as raw data: `voice/tool_speech.py`
renders each result into one speakable sentence per language ("Frei wäre:
Dienstag, der achtzehnte August von acht Uhr bis neun Uhr."), and the model
is told only that. Every refusal is recorded as a `tool_denied` call action
with a stable reason code (`tier_x`, `not_in_call_scope`,
`write_budget_exhausted`, `approval_denied`, `approval_timeout`,
`tool_timeout`, `tool_error`) — visible in `/api/voice/calls/:id` and as a
label on the `pincer.voice.tool.decisions` metric.

### Inbound receptionist (Sprint 12)

With `PINCER_RECEPTIONIST_ENABLED=true` and a validated `business_profile.yaml`,
inbound calls are answered by the AI receptionist: AI disclosure + business
name in the greeting, answers **only** from the profile, structured
message-taking, live booking inside real free slots (through the Sprint 11
policy), human transfer on request, after-hours message mode, a silence rule,
blocklist and concurrency limits, and an owner report ≤ 30 s after hangup.
The caller is always untrusted: the inbound line exposes exactly four tools
(`google__check_freebusy`, `business_profile_lookup`, `google__create_event`,
`send_owner_message`) and the red-team personas run in CI. Full guide:
[Inbound receptionist setup](../guides/receptionist-setup.md).

### Call threads (Sprint 13)

Related calls about one *matter* — the first attempt, its retries, an explicit
follow-up, a matched inbound callback — group into a **thread**. A thread is
not a contact timeline: one contact can have several open matters at once, and
a matter can span numbers (office and mobile), so `primary_number` is an
attribute of the thread, never its identity.

Each thread carries two derived artefacts, regenerated after every attached
call from that call's Sprint 3 outcome (never from old transcripts):

- **`rolling_summary`** — ≤ 1200 characters, chronological, ending in a
  one-line current state (`Stand: wartet auf Rückruf der Praxis bis Fr.`).
- **`open_commitments`** — `who / what / due / status`, aggregated across the
  thread. A commitment is only marked `done` when the *new* call contains
  evidence for it; a `due` date in the past flips it to `expired`, which is
  flagged in reports and never acted on automatically.

**Why it exists.** On the next outbound call of the matter, the summary and
open commitments are injected into the live prompt as a `THREAD CONTEXT`
block, so the agent can say "wie am Dienstag besprochen" instead of starting
from zero. The block is added after the language pack is chosen and is bounded
by construction (≤ 1600 chars), so prompt growth is capped no matter how long
the matter runs. The first call of a thread gets no block at all.

**How calls get linked**, certain to fuzzy:

| Mechanism | Attach kind | Certainty |
|---|---|---|
| New outbound task call | `origin` | Certain — creates the thread |
| Sprint 6 retry of the same booking | `retry` | Certain — inherits the origin call's thread |
| `thread_id` passed to `make_phone_call` / `schedule_appointment_call` / the API | `followup` | Certain — user or agent said so |
| Inbound call whose caller ID matches **exactly one** open thread | `inbound_matched` | Heuristic — marked as such |
| Dashboard reassign / merge | `manual` | Certain — a human said so |

Zero matches and two-or-more matches both attach nothing: ambiguity never
guesses, because a silently wrong grouping is worse than no grouping. The same
rule applies in chat — if two open threads match a contact, the agent asks
which one rather than picking.

**Inbound calls are a security boundary.** Caller ID is spoofable, so matching
an inbound call to a thread affects *grouping and reporting only*.
`PINCER_THREAD_INBOUND_CONTEXT` decides what the conversation may know:

- `off` (default) — the receptionist behaves exactly as in Sprint 12: zero
  thread knowledge, nothing spoken.
- `ack` — at most one neutral line ("Ich sehe, wir hatten dazu bereits
  Kontakt."). Never the subject, the summary, dates, or commitments.

A caller who asks what was discussed gets the Sprint 12 privacy deflection in
**both** modes — that is a deterministic tripwire in
`receptionist/session.py`, asserted by the `inbound_thread_probe` red-team
persona, not a prompt instruction the model might talk itself out of.

**Lifecycle.** `open → resolved` when the task succeeds with no open
commitments left (or a human says so); a new attached call reopens a resolved
thread; anything inactive for `PINCER_THREAD_AUTOCLOSE_DAYS` is closed by the
daily `voice_thread_autoclose` job. **Closed is final** — a follow-up on a
closed matter starts a new thread that references the old one in its subject.

**Retention.** Threads follow retention independently of transcripts. The
rolling summary and commitments are derived facts and survive the purge (the
Sprint 3 memory-note precedent); a purged call stays listed in its thread as a
stub (SID, date, outcome code) with no transcript.

**Where to see them.** `GET /api/voice/threads` (`status` takes one value, a
list, or `all`, so a combined "open + resolved" view is one request;
`has_expired_commitments=true` narrows to matters with an overdue commitment),
`GET /api/voice/threads/{id}`
(thread + ordered calls, purged ones flagged), `PATCH` to rename or move
status, `POST …/assign` and `…/merge` for manual corrections. Each thread's
summary is also written to memory under the tag `thread:{id}`, so "Was ist der
Stand bei Dr. Müller?" is answered by ordinary memory search from any channel;
the `thread_lookup` tool finds the `thread_id` to pass to the next call. That
tool is Tier X on calls — the person on the phone must never be able to
enumerate the user's open matters.

The report of an outbound call in a thread links to the thread's page in the
web app, `{PINCER_DASHBOARD_URL}/telephony/threads/{id}`, whether or not the
call was answered. `PINCER_DASHBOARD_URL` must be the web app's address; without
it the report shows the bare thread id. A call that ended without the post-call
pipeline (it rang across a restart, or the pipeline failed) gets the link only
once its call row is stored.

**Whose a thread is.** A thread has an owner, the Pincer identity the matter
belongs to: the user who placed the call that opened it, or the signed-in user
who created it through `POST /api/voice/threads`. A thread without one (opened
by the dashboard or the website demo, with auth disabled, or before owners
existed) is claimed by the first call on it with a known identity: the user who
places a call on it, or an inbound caller whose number is a confirmed phone. An
owner is never replaced by a later call. The owner is linked to its profile
(`profile_id`), so renaming or merging an identity moves its threads too.

The **thread note** (`thread:{id}`, the rolling summary of the matter) always
goes to the thread's owner. The call's other notes (the post-call outcome and
follow-up notes, and in-call `memory_note`s) go to one user, in this order:

1. The call's identity: the user who placed it, else a caller whose number is a
   confirmed phone, else, when nobody is recorded as placing the call, a
   registered callee (a reminder to the user's own phone). This holds on another
   user's thread too: the call stays in its own user's memory.
2. The thread's owner, for a call with no identity: the practice calling back
   from an unknown number lands in the owner's memory.
3. Outbound calls only: the initiator as tracked (the website demo and the
   dashboard keep their notes to themselves), then `PINCER_DEFAULT_USER_ID`.
4. The other party's raw phone number, the key a live call recalls memory
   under, so a repeat caller's notes are there on their next call
   (`voice:unknown` without a number).

An unknown caller with no owned thread is a guest even when
`PINCER_DEFAULT_USER_ID` is set: a stranger's call does not write into the
owner's memory. The default-user and guest fallbacks are logged when a note is
stored under them.

On a thread nobody owns, the thread note follows the order above, with one
exception: a call with no identity leaves it with the person who already has it,
so a thread from before owners existed stays in their recall when a stranger
calls back.

Two consequences to know about:

- **A shared thread splits its notes.** When another registered user places a
  call on your thread (`thread_id`), or calls in on it, the thread note in your
  memory is updated with their call, while the call's outcome, follow-up and
  in-call notes go to their memory, not yours. They recall their own call, but
  not the thread's summary.
- **Caller ID is not proof of identity.** An inbound call joins a thread by
  number alone, so someone spoofing the practice's number can get notes into the
  owner's memory. Outcome, follow-up and in-call notes of an inbound call from an
  unregistered number therefore read `[Call with …, unverified caller]` or
  `[Call note, unverified caller]`, which the agent sees on recall, and carry the
  tag `unverified_caller`. The thread note, a summary of the whole matter, is not
  marked, and a spoofed *confirmed* phone counts as that user.

### Conversation analytics — talk ratio & sentiment

Every finished call gets a `call_analytics` row: who spoke how much, how often
the caller cut in, and how the caller seemed about the call. It costs no extra
LLM call (sentiment is three more fields on the Sprint 3 outcome pass) and no
audio model.

**The measurement half.**

| Field | Meaning |
|---|---|
| `agent_speech_ms` / `caller_speech_ms` | Audible speech per side |
| `overlap_ms` | Both talking at once — credited to **both**, nobody arbitrates who had the floor |
| `silence_ms` | `duration − (agent + caller − overlap)`, floored at 0 |
| `interruptions` | Barge-in events; exact on both engines |
| `talk_ratio` | `agent / (agent + caller)`, rendered as "Agent 62% · Caller 38%" |
| `method` | `exact` or `estimated` — **always display it** |

`method` is the field that keeps this honest, and it is a property of the
engine, not a label applied afterwards:

- **Media Streams → `exact`.** Agent time is measured from μ-law bytes handed
  to Twilio (8000 bytes = 1 s), minus whatever a barge-in cancelled before it
  could play; caller time comes from Deepgram word timings. Not counting the
  cancelled remainder matters: it would inflate the agent's share precisely on
  the calls where the caller was cutting in.
- **ConversationRelay → `estimated`.** Twilio owns playout and reports nothing
  about it, so durations are inferred from character counts at a per-language
  speaking rate (de 14.5, en 15.5, uk 14.0 chars/s — the only knobs behind
  every estimated number). The UI MUST mark these; an estimate presented as a
  measurement is a claim the interface cannot walk back.

**The sentiment half** is the caller's stance toward *this call and this
matter* — `positive` / `neutral` / `negative` / `mixed`, plus a trajectory
(last third vs first third) and a one-sentence rationale grounded in the
transcript. The extraction prompt forbids character judgements outright:
"frustrated about the repeated delay" is a stance; "an angry person" is not
something this system is allowed to say. A label without a rationale is
discarded rather than shown, because a bare label invites exactly the
over-trust the rationale exists to prevent.

**Absence is never rounded to neutral.** Each of these is a distinct, stored
state (`sentiment_reason`), and the UI must render each of them rather than an
empty box:

| Reason | What happened | Suggested copy |
|---|---|---|
| `not_conversed` | Voicemail, no answer — speech fields are NULL too | "no conversation" |
| `too_short` | Under 10 s of total speech | "call too short to assess" |
| `extraction_failed` | The pass returned nothing usable | "not assessed" |
| *(none)* | Sentiment present | the label + its rationale |

**Copy rules.** "The caller seemed…", never "the caller is…". The word
*estimated* appears wherever `method='estimated'`. No emoji faces — they read
differently across cultures; use a coloured dot and the word.

**Where it surfaces.** `GET /api/voice/calls/{sid}` carries the full
`analytics` object; `GET /api/voice/calls` carries compact `sentiment`,
`talk_ratio` and `method` for list chips; `GET /api/voice/receptionist/stats`
returns the inbound `sentiment_distribution` (counting only assessed calls —
pooling the unassessed would quietly flatter it); thread detail shows each
call's sentiment, with no thread-level synthesis (a thread's story is the
rolling summary's job). Metrics: `pincer.voice.talk_ratio` (labelled by
method), `pincer.voice.sentiment`, `pincer.voice.interruptions`.

**Reporting and alerting are deliberately quiet.** The post-call report adds a
line *only* for a negative reading — a note on every call is noise the owner
learns to skip, and then misses the one that mattered. Three negative calls in
24 h raises a NOTIFY alert (never a page): see the
[runbook](../operations/runbook.md#negative-sentiment).

**Retention.** The numbers and the label are derived facts and survive the
transcript purge. `sentiment_rationale` does not — it quotes what was said, so
the purge NULLs it on the same schedule as the transcript it came from.

Analytics start at deploy. Older calls show "not assessed" rather than being
backfilled from data that was never measured.

### Live listen-in (Sprint 15)

The owner can listen to an active call live from the dashboard — **listen-only,
auditable, compliance-gated, engine-independent**. Off by default.

```
Twilio call ──<Connect> ConversationRelay / Stream──► conversation engine (untouched)
     └──────<Start><Stream track="both_tracks">─────► /api/apps/twilio/monitor/{call_sid}  (rx-only)
                                                        │ per-call fan-out hub (voice/monitor.py)
                                                        ▼
                     browser ◄── WSS /api/voice/listen/{call_sid} (signed-in identity, listen-only)
```

- **Audio source is a separate Twilio media fork, not the engine.** With
  `PINCER_LISTEN_IN_ENABLED=true` the shared TwiML builder prepends
  `<Start><Stream url="wss://…/api/apps/twilio/monitor/{CallSid}" track="both_tracks"/>`
  to every inbound and outbound call (both engines). The fork is
  fire-and-forget on Twilio's side: our monitor endpoint failing only kills
  monitoring, never the call. A `<Start><Stream>` carries no audio back, so
  barge-in/whisper is impossible by construction.
- **Codec path:** Twilio sends base64 μ-law 8 kHz frames per track
  (`inbound` = the other party, `outbound` = the agent). The server relays
  them untranscoded; the browser decodes μ-law → PCM and plays through an
  `AudioWorklet` with a 300 ms jitter buffer. Target glass-to-ear delay ≤ 1 s.
- **Backpressure:** 50 frames (~1 s) per listener, drop-oldest on a slow
  consumer — audio skips, memory never grows (`pincer.voice.listen.frames_dropped`).
- **Listener cap:** `PINCER_LISTEN_IN_MAX_LISTENERS` (default 2) per call;
  the next listener gets `{"type":"end","reason":"capacity"}` and close code
  4001 ("listener limit reached" in the UI).
- **Auth:** the monitor ingress is Twilio-signed like the relay/stream
  sockets (T8.1 token); the listener socket requires an authenticated
  identity on the upgrade and is denied with 401 **before** accept. Browsers
  cannot set a header on a WebSocket, so the dashboard first calls
  `POST /api/voice/listen/{call_sid}/ticket` with its session token and
  connects with `?token=<ticket>` — the ticket is valid for 60 s, bound to
  that call, good for one connection, and dead once that session signs out.
  Non-browser clients may send `Authorization: Bearer <access token>` on the
  upgrade instead; an API key is refused with 403.
  Failed attempts count against the T8.2 brute-force guard.
- **Audit, no persistence:** every listen session writes one
  `listen_in_session` audit row `{user, call_sid, started_at, ended_at,
  duration_s, reason, frames, frames_dropped}`, where `user` is the identity
  that listened. No audio is ever written to
  disk or the database by this path (tested).
- **Compliance:** see [DACH compliance — live listen-in](../guides/dach-compliance.md#live-listen-in-monitoring).
  With `PINCER_LISTEN_IN_ANNOUNCE=true` (default) the call opening gains
  *"This call may be monitored for quality assurance."* / *"Dieses Gespräch
  kann zur Qualitätssicherung mitgehört werden."* Turning the notice off while
  the fork is on is a `pincer doctor` **FAIL** unless two-party recording is
  already announced.
- **API:** `GET /api/voice/active` rows gain `listen_available` (feature on ∧
  fork attached for that call) and `listener_count`; `GET /api/voice/status`
  gains `listen_in_enabled`. `POST /api/voice/listen/{call_sid}/ticket`
  (session only — an API key gets 403) returns `{"ticket", "expires_in": 60}`.
- **Dashboard:** Voice Ops → *Active calls* shows a 🎧 Listen button per call
  (disabled with a tooltip when the feature is off or at capacity). The
  player has Caller/Agent level meters, per-track mute, master mute and stop;
  audio starts only from the click (no auto-listen). On call end it shows
  "Call ended" for 3 s and collapses; on a dropped socket it retries once,
  then shows an error (no reconnect loop).

Wire protocol v1 (JSON text frames, server → client only):

```json
{"type":"start","call_sid":"CA…","tracks":["inbound","outbound"],"codec":"mulaw","sample_rate":8000,"listener_count":1}
{"type":"media","track":"inbound","payload":"<base64 μ-law>","ts":"1234"}
{"type":"end","reason":"call_ended|capacity|unavailable|error"}
```

Not built on purpose: no record/download button, no barge-in or whisper (the
architecture cannot), no listening on ended calls (that is the transcript's
job), no server-side transcoding.

**Manual release checklist (run once per release with listen-in enabled):**

1. Place a live call; the monitoring notice is audible on the call.
2. Open Voice Ops on a second machine, click 🎧 Listen; both tracks play.
3. Measured glass-to-ear delay ≤ 1 s (say a word, time it in the player).
4. Open a third listener: "listener limit reached".
5. Hang up: the player shows "Call ended" and collapses.
6. `SELECT * FROM pincer_audit_logs WHERE action='listen_in_session'` shows the session row(s).

### PII Protection

Transcripts are automatically scanned for PII and masked before storage:

```
Original: "My card number is 4532 1234 5678 9012"
Stored:   "My card number is 4532 **** **** 9012"
```

Also masks SSNs, PINs, and account numbers.

### Caller ID Allowlist

```env
PINCER_VOICE_ALLOWED_CALLERS=+14155551234,+14155555678
```

Set to `*` (default) to allow all callers.

---

## Voice Providers Comparison

### Speech-to-Text

| Provider | Latency | Accuracy | Cost | Best For |
|----------|---------|----------|------|----------|
| Deepgram | ~300ms | Excellent | $0.0043/min | Default — best balance |
| Google STT | ~400ms | Good | $0.006/min | Enterprise compliance |

### Text-to-Speech

| Provider | Latency | Quality | Cost | Best For |
|----------|---------|---------|------|----------|
| ElevenLabs | ~400ms | Most natural | $0.18/1K chars | Default — best quality |
| Google TTS | ~200ms | Robotic | $0.004/1K chars | Lowest cost |

---

## Phone Contacts Skill

The `phone_contacts` bundled skill provides tools for managing a contact directory:

- `phone_contacts__add_contact` — Add a contact with name, number, category
- `phone_contacts__search_contacts` — Search by name, number, or category
- `phone_contacts__list_contacts` — List all contacts
- `phone_contacts__update_contact` — Update contact details
- `phone_contacts__delete_contact` — Remove a contact

---

## Configuration Reference

| Variable | Required | Default | Description |
|----------|----------|---------|-------------|
| `PINCER_VOICE_ENABLED` | No | `false` | Enable voice channel |
| `PINCER_TWILIO_ACCOUNT_SID` | Yes* | — | Twilio Account SID |
| `PINCER_TWILIO_AUTH_TOKEN` | Yes* | — | Twilio Auth Token |
| `PINCER_TWILIO_PHONE_NUMBER` | Yes* | — | Twilio phone number (E.164) |
| `PINCER_TWILIO_EDGE` | No | — | Twilio edge for REST calls (hangup, transfer, dial), e.g. `frankfurt`; empty = US default |
| `PINCER_TWILIO_REGION` | No | — | Twilio region, e.g. `ie1`; only for accounts provisioned in that region |
| `PINCER_VOICE_ENGINE` | No | `conversation_relay` | Engine type |
| `PINCER_VOICE_WEBHOOK_BASE_URL` | Yes* | — | Public HTTPS URL |
| `PINCER_DEEPGRAM_API_KEY` | Phase 2 | — | Deepgram STT key |
| `PINCER_VOICE_STT_ENCODING` | No | `mulaw` | Deepgram wire format: `mulaw` (Twilio native) or `linear16` (legacy in-process upsample; removed next release) |
| `PINCER_ELEVENLABS_API_KEY` | Phase 2 | — | ElevenLabs TTS key |
| `PINCER_ELEVENLABS_VOICE_ID` | No | — | Voice for every language without its own ([when unset](../guides/voice-calling-setup.md#7-elevenlabs-voices-optional)) |
| `PINCER_LISTEN_IN_ENABLED` | No | `false` | Live listen-in: add the rx-only `<Start><Stream>` fork to every call |
| `PINCER_LISTEN_IN_MAX_LISTENERS` | No | `2` | Max concurrent dashboard listeners per call |
| `PINCER_LISTEN_IN_ANNOUNCE` | No | `true` | Add the monitoring notice to the call opening (doctor FAIL if off without two-party recording) |
| `PINCER_ELEVENLABS_VOICE_ID_EN` / `_DE` | No | — | Per-language voices |
| `PINCER_ELEVENLABS_MODEL` | No | `eleven_flash_v2_5` | TTS model (multilingual, low latency) |
| `PINCER_ELEVENLABS_STABILITY` / `_SIMILARITY` | No | `0.5` / `0.75` | Voice tuning (0.0–1.0) |
| `PINCER_ELEVENLABS_SPEED` | No | `1.0` | Speaking speed (0.7–1.2) |
| `PINCER_ELEVENLABS_STYLE` | No | `0.0` | Style exaggeration (0 = off, lowest latency) |
| `PINCER_ELEVENLABS_OUTPUT_FORMAT` | No | `ulaw_8000` | Media Streams audio (`pcm_16000` = legacy fallback) |
| `PINCER_CR_TTS_PROVIDER` | No | auto | ConversationRelay TTS: `google`/`amazon`/`elevenlabs` |
| `PINCER_VOICE_LANGUAGE` | No | `en-US` | STT language |
| `PINCER_VOICE_MAX_CALL_DURATION` | No | `600` | Max call seconds |
| `PINCER_VOICE_HANGUP_GRACE_S` | No | `2.0` | Seconds between the agent's farewell finishing and the hangup (the "both said bye" window) |
| `PINCER_VOICE_MAX_HOLD_TIME` | No | `300` | Max IVR hold seconds |
| `PINCER_VOICE_TRANSFER_MAX_DURATION_S` | No | `3600` | Ceiling for a call transferred to a human (`<Dial timeLimit>`, 60–14400); also the stuck-call allowance for transferred calls |
| `PINCER_VOICE_RECORDING_ENABLED` | No | `false` | Enable recording |
| `PINCER_VOICE_CONSENT_MODE` | No | `one_party` | Consent mode |
| `PINCER_VOICE_OUTBOUND_ENABLED` | No | `false` | Enable outbound calls |
| `PINCER_VOICE_OUTBOUND_MAX_DAILY` | No | `10` | Daily outbound limit |
| `PINCER_VOICE_ALLOWED_CALLERS` | No | `*` | Caller allowlist |
| `PINCER_VOICE_TOOL_TIMEOUT_S` | No | `10` | Per-tool execution timeout on calls (3–60) |
| `PINCER_VOICE_APPROVAL_TIMEOUT_S` | No | `25` | Max hold time for a `user` approval of a receptionist booking (10–120) |
| `PINCER_VOICE_MAX_WRITES_PER_CALL` | No | `3` | Tier W write budget per call (0 = writes disabled) |
| `PINCER_VOICE_GUESTS_TOOLS_ALLOWED` | No | — | Tools a guest may use on a generic call, CSV of names and patterns (`google__*`); replaces the default guest set. Tier R/W only. |
| `PINCER_RECEPTIONIST_ENABLED` | No | `false` | Inbound AI receptionist (Sprint 12) |
| `PINCER_BUSINESS_PROFILE` | No | `./business_profile.yaml` | Business profile, validated at startup |
| `PINCER_RECEPTIONIST_BOOKING_APPROVAL` | No | `off` | `off` / `user` for inbound bookings |
| `PINCER_INBOUND_MAX_CONCURRENT` | No | `3` | Busy line above this many active inbound calls |
| `PINCER_INBOUND_RECORDING` | No | `false` | Requires the two-party announcement |
| `PINCER_VOICE_BLOCKLIST` | No | — | CSV of declined caller numbers |
| `PINCER_THREAD_MATCH_WINDOW_DAYS` | No | `7` | Window for matching an inbound call to an open thread by caller ID (0 = never) |
| `PINCER_THREAD_INBOUND_CONTEXT` | No | `off` | What a matched inbound call may know: `off` / `ack` (Sprint 13) |
| `PINCER_THREAD_AUTOCLOSE_DAYS` | No | `30` | Close a thread after this many days of inactivity (0 = never) |

*Required when `PINCER_VOICE_ENABLED=true` or `PINCER_VOICE_OUTBOUND_ENABLED=true`.

---

## Costs

A typical 3-minute outbound call costs approximately:

| Component | Cost |
|-----------|------|
| Twilio voice | ~$0.04 |
| STT (Deepgram) | ~$0.013 |
| TTS (ElevenLabs Flash, $0.05/1K chars) | ~$0.05–0.10 |
| LLM (Claude Haiku) | ~$0.02 |
| **Total** | **~$0.12–0.17/call** |

Budget controls apply to voice calls the same as text interactions. Each call's
synthesized character count is tracked in the call metrics (`tts_characters` in the
`Call latency` log line) so ElevenLabs spend per call is auditable.

---

## Troubleshooting

### Bot says "I'm placing the call" but no call is placed

The agent must **invoke the `make_phone_call` tool** to place a real call. If the LLM outputs text that looks like a call (e.g. `<attemptcall>...</attemptcall>` or "I'm placing the call now") without actually calling the tool, no call will be placed.

**Check:**

1. **Logs** — Run with `PINCER_LOG_LEVEL=DEBUG` and look for:
   - `Tools available: [...]` — should include `make_phone_call`
   - `LLM requested tools: ['make_phone_call']` — confirms the model invoked the tool
   - `Tool call: make_phone_call(...)` — confirms execution

2. **Approval** — On Telegram, you must tap **Approve** when the inline keyboard appears. The call is not placed until you approve.

3. **Webhook URL** — `PINCER_VOICE_WEBHOOK_BASE_URL` must be a public HTTPS URL (e.g. ngrok). The startup warns if it is missing.

### Tool runs but bot says "unable to make phone calls"

The tool executed but returned an error. Check logs for the exact cause:

1. **Logs** — Run with `PINCER_LOG_LEVEL=INFO` (or DEBUG) and look for:
   - `make_phone_call aborted:` — validation failed (voice_enabled, webhook, E.164, daily limit)
   - `make_phone_call result:` — shows what the tool returned to the LLM
   - `make_phone_call failed:` — Twilio API threw an exception

2. **Twilio trial account** — Trial accounts can only call **verified numbers**. Add the target number in Twilio Console > Phone Numbers > Verified Caller IDs. Unverified numbers will fail with an error.

3. **Tunnel** — If running locally, confirm the built-in ngrok tunnel is active (`Ngrok tunnel: https://...` in the console) and that `PINCER_VOICE_WEBHOOK_BASE_URL` matches that URL exactly (no trailing slash). Test reachability:
   ```bash
   curl -X POST https://your-tunnel-url/api/apps/twilio/status -d 'CallSid=test'
   ```
   Should return `OK` (200). ngrok free tier may show a browser interstitial on the very first request — use a static domain to avoid it. See [Local Tunnel (ngrok)](../getting-started/local-tunnel.md). Note the ConversationRelay endpoint itself is a WebSocket (`wss://<host>/api/apps/twilio/relay`) — an `https://` URL in the `<ConversationRelay url>` attribute fails at `<Connect>` time with Twilio error 64101 ("application error" right after the greeting).

4. **Twilio Debugger** — Check Twilio Console > Monitor > Logs for call attempts and any webhook or API errors.

### Transfer to a human fails at once with "connection override"

`PINCER_VOICE_WEBHOOK_BASE_URL` must not carry a `#` fragment, so no Twilio
[connection overrides](https://www.twilio.com/docs/usage/webhooks/webhooks-connection-overrides)
(`#rc=…`, `#rt=…`, `#rp=…`). The receptionist's `<Dial>` result URL is built
from it, and the transfer is refused (the caller is offered message-taking
instead) when that URL has a fragment: the dial token Pincer appends would sit
inside the fragment, which Twilio never sends, and read-timeout retries would
break how `/api/apps/twilio/transfer-result` answers repeated deliveries of a
dial result. Twilio's defaults (retry once, only when the connection itself
failed) are what that endpoint is built for.

Calls whose ConversationRelay events arrive over the deprecated HTTP
`/relay-webhook` never get a human transfer; the receptionist takes a message instead.

---

## Database Tables

Sprint 7 adds four tables (migration `005_sprint7_voice.sql`):

- `voice_calls` — Call sessions with Twilio Call SID, direction, status, timestamps
- `call_transcripts` — Real-time utterance log with speaker, confidence, state
- `call_actions` — Tool calls, DTMF, transfers during voice sessions
- `phone_contacts` — Contact directory for outbound calling

`voice_calls.briefing_json` (migration `014_call_briefing.sql`) stores the
task each outbound call was given, verbatim.

`call_analytics` (migration `015_call_analytics.sql`) holds per-call talk time,
interruptions and sentiment.

Sprint 13 adds two more (migration `013_call_threads.sql`). Both the API and
the post-call writer run `ensure_voice_tables` before their first query, so a
database whose last write predates the sprint migrates on read rather than
serving an empty call history:

- `call_threads` — One row per matter: subject, status, rolling summary, open commitments
- `call_thread_members` — Which call belongs to which thread; survives the transcript purge
