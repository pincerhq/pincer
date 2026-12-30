"""
WhatsApp channel using neonize (whatsmeow Go backend).

Features:
- QR code pairing, shown by `pincer whatsapp setup` or the API (see `whatsapp_lifecycle`)
- Text messages, voice notes, images, documents
- Self-chat mode (user messages themselves, agent responds)
- DM allowlist (only approved phone numbers)
- Group chat (respond only to a trigger word, a reply to the bot's message
  when PINCER_WHATSAPP_GROUP_TRIGGER_ON_REPLY is on (default), or an
  @-mention when PINCER_WHATSAPP_GROUP_TRIGGER_ON_MENTION is on)
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
import re
import threading
import time
import weakref
from collections import defaultdict, deque
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

try:
    import neonize
    from neonize.aioze import events as _neonize_events
    from neonize.aioze.client import NewAClient
    from neonize.aioze.events import (
        ClientOutdatedEv,
        ConnectedEv,
        ConnectFailureEv,
        LoggedOutEv,
        MessageEv,
        PairStatusEv,
        StreamErrorEv,
        StreamReplacedEv,
        TemporaryBanEv,
    )
    from neonize.proto.waE2E.WAWebProtobufsE2E_pb2 import Message as _WAMessageProto
    from neonize.utils import Jid2String, build_jid
    from neonize.utils import log as neonize_log
    from neonize.utils.enum import ChatPresence, ChatPresenceMedia

    HAS_NEONIZE = True
    _NEONIZE_VERSION = getattr(neonize, "__version__", "unknown")
except ImportError:
    HAS_NEONIZE = False
    NewAClient = None  # type: ignore[assignment,misc]
    neonize_log = None  # type: ignore[assignment]
    _neonize_events = None  # type: ignore[assignment]
    _WAMessageProto = None  # type: ignore[assignment,misc]
    ChatPresence = None  # type: ignore[assignment,misc]
    ChatPresenceMedia = None  # type: ignore[assignment,misc]
    _NEONIZE_VERSION = "not installed"

from pincer.channels import whatsapp_store
from pincer.channels.approval_text import new_answer_code, norm_emoji, parse_coded_yes_no, parse_yes_no
from pincer.channels.base import (
    TURN_FAILED_TEXT,
    BaseChannel,
    ChannelType,
    IncomingMessage,
    MessageHandler,
)
from pincer.channels.group_trigger import matches_group_trigger, strip_group_triggers
from pincer.config.channels import WHATSAPP_SQLITE_FILE, is_postgres_url
from pincer.core.approval import ApprovalOutcome, PromptQueue, await_decision, prompt_queue_timeout

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    import qrcode
    from neonize.proto.waE2E.WAWebProtobufsE2E_pb2 import (
        Message as WAMessage,
    )

    from pincer.config import Settings
    from pincer.core.identity import IdentityResolver

logger = logging.getLogger(__name__)

_REPLY_NOT_SENT_TEXT = "⚠️ I couldn't deliver my full reply. Please check the result before asking again."

# The group whose message is being handled in this task: (sender_phone,
# (group user, server)). Set by _on_message around the handler, so approval
# prompts and progress for that message go back to the group, while sends from
# other tasks (scheduler, notifications, the sender's concurrent DM) don't.
# A task the handler itself spawns inherits it.
_active_group: contextvars.ContextVar[tuple[str, tuple[str, str]] | None] = contextvars.ContextVar(
    "whatsapp_active_group", default=None
)

MAX_WHATSAPP_MESSAGE_LENGTH = 4096


@dataclass
class _PendingPrompt:
    """An approval or question waiting for the user's answer."""

    future: asyncio.Future[Any]
    # The group (user, server) the prompt went to, or None for a direct chat.
    # An answer only counts in that chat.
    chat: tuple[str, str] | None
    # For a prompt the user didn't start (an MCP client's): a typed answer
    # must carry this code, and other text is a normal message.
    code: str | None = None


# Remediation text keyed by neonize ConnectFailureReason enum values.
# Kept as plain ints so tests can exercise the map without the neonize stub.
# (2=LOGGED_OUT, 3=TEMP_BANNED, 4=MAIN_DEVICE_GONE, 6=CLIENT_OUTDATED, 7=BAD_USER_AGENT)
_WA_CLIENT_OUTDATED_ACTION = (
    "WhatsApp rejected the client protocol version. "
    "Run `uv pip install -U 'neonize>=0.5.2'` (or `pip install -U neonize`) and restart. "
    "See docs/whatsapp-troubleshooting.md if already on the latest neonize."
)
_WA_LOGGED_OUT_ACTION = (
    "Phone removed the linked device. To re-pair it, use the dashboard (Settings), "
    "GET /api/settings/channels/whatsapp or `pincer whatsapp setup`."
)
_WA_TEMP_BANNED_ACTION = (
    "WhatsApp temporarily banned this number. Wait out the ban; the Linked Devices "
    "screen in WhatsApp shows the remaining duration."
)
_WA_STREAM_REPLACED_ACTION = (
    "Another process connected with the same WhatsApp session. Run only one Pincer per session store, "
    "then reconnect: open Settings in the dashboard, or restart."
)
_WA_MAIN_DEVICE_GONE_ACTION = (
    "The primary phone is offline or logged out of WhatsApp. Re-verify the primary "
    "device, then delete the neonize session and re-pair."
)
_WA_BAD_USER_AGENT_ACTION = (
    "WhatsApp rejected the client user-agent — upgrade neonize "
    "(`pip install -U neonize`). See docs/whatsapp-troubleshooting.md if already latest."
)

_WA_CONNECT_FAILURE_REMEDIATION: dict[int, tuple[str, str]] = {
    2: ("logged_out", _WA_LOGGED_OUT_ACTION),
    3: ("temp_banned", _WA_TEMP_BANNED_ACTION),
    4: ("main_device_gone", _WA_MAIN_DEVICE_GONE_ACTION),
    6: ("client_outdated", _WA_CLIENT_OUTDATED_ACTION),
    7: ("bad_user_agent", _WA_BAD_USER_AGENT_ACTION),
}


# whatsmeow shows a pairing's first QR code for 60s and each later one for 20s,
# then gives up. The QR callback doesn't carry these times.
_QR_FIRST_TTL = 60.0
_QR_NEXT_TTL = 20.0
# How long `start()` waits: all six codes of a pairing, and a little more.
_WA_CONNECT_TIMEOUT = 165
# How long a pairing may take to show its first code, to follow an expired code
# with a new one, and to connect once the code was scanned.
_QR_FIRST_WAIT = 30.0
_QR_NEXT_GRACE = 5.0
_PAIRED_CONNECT_WAIT = 60.0
# How long to wait for the Go client, and for its connect call, to end.
_CLIENT_STOP_TIMEOUT = 5.0
# How long whatsmeow may take to delete the session of an unlinked device.
_UNLINK_TIMEOUT = 5.0
# How long to wait for a LoggedOut/ConnectFailure handler (scheduled with
# call_soon_threadsafe) after the connect task has already ended.
_WA_LOGIN_ERROR_GRACE = 1.0


class WhatsAppTimeoutError(RuntimeError):
    """WhatsApp did not connect in time."""


class WhatsAppNotAuthorizedError(RuntimeError):
    """No WhatsApp account is linked: WhatsApp asked for a QR scan."""


@dataclass(frozen=True)
class PairingCode:
    """A QR code WhatsApp issued, and when (`time.monotonic()`) it stops working."""

    payload: bytes
    expires_at: float

    @property
    def ttl(self) -> int:
        """Whole seconds left, 0 once expired."""
        return max(0, int(self.expires_at - time.monotonic()))

    def qr(self, *, box_size: int, border: int) -> qrcode.QRCode[Any]:
        """The code to draw, as an image or in the terminal."""
        import qrcode

        qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_L, box_size=box_size, border=border)
        qr.add_data(self.payload)
        qr.make(fit=True)
        return qr


async def _ignore_qr(_client: Any, _qr_data: bytes) -> None:
    """The QR callback of a client that was dropped."""


def _split_whatsapp_message(text: str, max_len: int = MAX_WHATSAPP_MESSAGE_LENGTH) -> list[str]:
    """Split long text at paragraph → line → hard boundaries so nothing is lost."""
    if len(text) <= max_len:
        return [text]

    chunks: list[str] = []
    current = ""
    for paragraph in text.split("\n\n"):
        if len(paragraph) > max_len:
            if current.strip():
                chunks.append(current.strip())
                current = ""
            for line in paragraph.split("\n"):
                while len(line) > max_len:
                    chunks.append(line[:max_len])
                    line = line[max_len:]
                if len(current) + len(line) + 1 > max_len:
                    if current.strip():
                        chunks.append(current.strip())
                    current = line + "\n"
                else:
                    current += line + "\n"
        elif len(current) + len(paragraph) + 2 > max_len:
            if current.strip():
                chunks.append(current.strip())
            current = paragraph + "\n\n"
        else:
            current += paragraph + "\n\n"

    if current.strip():
        chunks.append(current.strip())
    return chunks or [text[:max_len]]


class WhatsAppChannel(BaseChannel):
    """WhatsApp channel using neonize (whatsmeow Go backend)."""

    channel_type = ChannelType.WHATSAPP

    def __init__(self, settings: Settings, identity: IdentityResolver | None = None) -> None:
        if not HAS_NEONIZE:
            raise ImportError(
                "neonize is required for WhatsApp support. Install it with: pip install neonize (requires libmagic)"
            )
        self._settings = settings
        self._identity = identity
        self._client: NewAClient | None = None
        self._handler: MessageHandler | None = None
        self._own_jid: str | None = None
        self._own_jid_full: str | None = None
        self._own_lid: str | None = None
        self._connected = asyncio.Event()
        # Set by login-failure handlers. Consumed by wait_ready() to turn silent
        # upstream rejections (err-client-outdated etc.) into loud errors.
        self._login_error: str | None = None
        self._logged_out = False
        self._connect_task: Any = None
        self._connect_watched = False
        self._opened_at = 0.0
        # The pairing in progress: its current QR code, how many it has shown,
        # and when the phone scanned one.
        self.pairing_code: PairingCode | None = None
        self._qr_shown = asyncio.Event()
        self._qr_count = 0
        self._paired_at: float | None = None
        # Called with each new QR code (`pincer whatsapp setup` prints it).
        self.on_qr: Callable[[PairingCode], None] | None = None
        # Called when WhatsApp ends or refuses the login, for whatever reason (see
        # `login_error`): whatsmeow does not reconnect after that.
        self.on_login_failure: Callable[[], Awaitable[None]] | None = None
        self._pending_approvals: dict[str, _PendingPrompt] = {}
        self._pending_inputs: dict[str, _PendingPrompt] = {}
        # ("approval" | "input", user_id) → lock; one prompt of each kind per user at a time.
        self._prompt_locks: defaultdict[tuple[str, str], asyncio.Lock] = defaultdict(asyncio.Lock)
        self._approval_queue = PromptQueue()
        # message_id of approval prompt → user_id; used to accept 👍/👎 reactions.
        self._approval_prompt_ids: dict[str, str] = {}
        # Per-user in-place progress message: user_id → {id, jid, tools}
        self._progress: dict[str, dict[str, Any]] = {}
        # Reply targets learned from inbound messages: sender_phone → (user, server).
        # Needed because sender_phone may be a LID user part that only resolves on
        # the "@lid" server — `build_jid(lid_user)` defaults to "@s.whatsapp.net"
        # and the WA server rejects it with "no LID found". Never a group: a
        # proactive send (reminder, notification) must not land in a group.
        self._reply_targets: dict[str, tuple[str, str]] = {}
        # Bare ids whatsmeow's store doesn't know as a LID (see _jid_for).
        self._not_lids: set[str] = set()
        # LID senders whose phone placeholder was looked up and promoted this
        # run (see _promote_sender), and the lookups still in flight.
        self._lids_checked: set[str] = set()
        self._lid_checks: dict[str, asyncio.Task[None]] = {}

        # Echo prevention: skip processing messages Pincer just sent.
        self._recent_sent_ids: set[str] = set()
        self._recent_sent_ids_order: deque[str] = deque()
        self._max_recent_sent_ids = 100
        # Ids of messages Pincer sent, kept apart from the echo set above (which
        # drops each id on its echo) so a group reply quoting one of them is
        # recognised. In memory only: replies to messages sent before a restart
        # need a trigger word.
        self._pincer_message_ids: set[str] = set()
        self._pincer_message_ids_order: deque[str] = deque()
        self._max_pincer_message_ids = 1000

    @property
    def name(self) -> str:
        return "whatsapp"

    async def resolve_internal_user_id(self, identifier: str) -> str:
        """Resolve a WhatsApp phone JID (without +) to the account's internal LID.

        whatsmeow only knows the LID of a phone it has seen a message from. For
        any other phone number the identifier is returned unchanged and stored
        as a placeholder; the contact's first LID-addressed message reveals
        their phone (see `_sender_pn`), and `_on_message` swaps the placeholder
        for the LID via `IdentityResolver.promote_channel_id`. A failed lookup
        raises, so the identity layer leaves the pair out instead of storing a
        guess.
        """
        identifier = identifier.removeprefix("+").removeprefix("@")
        from neonize.utils.jid import build_jid

        lid_jid = await self._client.get_lid_from_pn(build_jid(identifier))
        if lid_jid.User:
            return lid_jid.User
        # whatsmeow answers an unknown phone→LID mapping with an empty JID
        # rather than an error; that "" must never become a channel ID, or
        # every not-yet-seen contact would share one identity.
        logger.debug("Whatsapp: no LID known yet for %r, keeping the phone number", identifier)
        return identifier

    # ── Interactive prompts (approval / ask_user) ────

    # Shaped like Telegram's approval: returns True/False. On WhatsApp there
    # are no inline buttons, so we ask the user to reply yes/no (or react) and
    # consume their answer in the chat the prompt went to.
    async def request_approval(
        self,
        user_id: str,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        requested_by: str | None = None,
    ) -> ApprovalOutcome:
        """Ask *user_id* to approve a tool call; *requested_by* names a non-agent requester (an MCP client)."""
        if self._client is None:
            logger.warning("WA approval for %s requested while WhatsApp is not connected", tool_name)
            return ApprovalOutcome.UNAVAILABLE
        # One prompt per user at a time: a second request for the same user
        # waits (bounded) instead of replacing the prompt the user is answering.
        async with self._approval_queue.turn(user_id, prompt_queue_timeout(requested_by)) as my_turn:
            if not my_turn:
                logger.info("WA approval for %s / %s not shown: an earlier prompt is still open", user_id, tool_name)
                return ApprovalOutcome.BUSY
            return await self._ask_approval(user_id, tool_name, arguments, requested_by)

    async def _ask_approval(
        self, user_id: str, tool_name: str, arguments: dict[str, Any], requested_by: str | None = None
    ) -> ApprovalOutcome:
        args_preview = ", ".join(f"{k}={v}" for k, v in arguments.items())
        if len(args_preview) > 200:
            args_preview = args_preview[:200] + "…"
        chat = self._active_group_for(user_id)
        code = new_answer_code() if requested_by else None
        reply = f"*yes {code}* / *no {code}*" if code else "*yes* / *no*"
        how_to_answer = (
            f"Reply {reply} or react 👍 / 👎 (within 2 min)."
            if chat is not None
            else f"Reply {reply}, or react with 👍 / 👎."
        )
        origin = f"Requested by: {requested_by}\n" if requested_by else ""
        prompt = f"🔐 *Approval required*\n\n{origin}Tool: `{tool_name}`\nArgs: `{args_preview}`\n\n{how_to_answer}"
        prompt_id: str | None = None
        try:
            prompt_id = await self._send_tracked(user_id, prompt)
        except Exception as e:
            # Can't reach the user to ask: the agent reports it as "could not
            # be requested", not as a decline.
            logger.warning(
                "WA approval prompt undeliverable to %s for %s (%s); approval unavailable.",
                user_id,
                tool_name,
                e,
            )
            return ApprovalOutcome.UNAVAILABLE

        loop = asyncio.get_running_loop()
        pending = _PendingPrompt(loop.create_future(), chat, code)
        self._pending_approvals[user_id] = pending
        if prompt_id:
            self._approval_prompt_ids[prompt_id] = user_id
        try:
            outcome = await await_decision(pending.future, 120)
        finally:
            if self._pending_approvals.get(user_id) is pending:
                del self._pending_approvals[user_id]
            if prompt_id:
                self._approval_prompt_ids.pop(prompt_id, None)
        if outcome is ApprovalOutcome.TIMED_OUT:
            logger.info("WA approval timed out for %s / %s", user_id, tool_name)
        return outcome

    async def request_input(self, user_id: str, question: str) -> str:
        """Prompt the user and wait for their next message as the answer."""
        if self._client is None:
            return "[WhatsApp not connected]"
        async with self._prompt_locks[("input", user_id)]:
            return await self._ask_input(user_id, question)

    async def _ask_input(self, user_id: str, question: str) -> str:
        chat = self._active_group_for(user_id)
        try:
            await self.send(user_id, question)
        except Exception as e:
            logger.warning("WA input prompt undeliverable to %s (%s)", user_id, e)
            return "[Could not deliver question to user]"
        loop = asyncio.get_running_loop()
        pending = _PendingPrompt(loop.create_future(), chat)
        self._pending_inputs[user_id] = pending
        try:
            return await asyncio.wait_for(pending.future, timeout=120)
        except TimeoutError:
            return "[No response from user — timed out after 120s]"
        finally:
            if self._pending_inputs.get(user_id) is pending:
                del self._pending_inputs[user_id]

    @staticmethod
    def _active_group_for(user_id: str) -> tuple[str, str] | None:
        """The group whose message from *user_id* this task is handling (see _active_group), or None."""
        active = _active_group.get()
        return active[1] if active is not None and active[0] == user_id else None

    # A group answer may carry a few words ("yes, go ahead"), not a sentence:
    # the requester may be talking to the other members.
    _GROUP_ANSWER_MAX_WORDS = 3

    def _parse_yes_no(self, text: str, *, max_words: int | None = None, code: str | None = None) -> bool | None:
        """Read a yes/no answer, ignoring our own mention and ids and the group trigger words.

        So "@<our number> yes" and "pincer, yes!" both count as "yes". A
        message that mentions anyone else is addressed to them, not an answer:
        "@Alice yes" is None. ``max_words`` is skipped when the message
        addresses us by mention or trigger word, since it is then not chatter.
        With ``code``, only an answer carrying it counts ("yes 4821").
        """
        text = text or ""
        own_ids = self._own_ids()
        mentions = re.findall(r"@(\d+)", text)
        if any(m not in own_ids for m in mentions):
            return None
        trigger = self._settings.whatsapp_group_trigger
        if mentions or matches_group_trigger(text, trigger):
            max_words = None
        t = text
        for own_id in own_ids:
            t = re.sub(rf"(?<!\d){re.escape(own_id)}(?!\d)", " ", t)
        t = strip_group_triggers(t, trigger)
        if code is not None:
            return parse_coded_yes_no(t, code)
        return parse_yes_no(t, max_words=max_words)

    _REACTION_APPROVE = frozenset(norm_emoji(e) for e in ("👍", "✅", "👌", "❤️", "🙏"))
    _REACTION_DENY = frozenset(norm_emoji(e) for e in ("👎", "❌", "🚫"))

    def _sender_ids(self, source: Any) -> set[str]:
        """Every id the sender of a message may be known by.

        The requester's user_id is whichever form their first message used, a
        LID or a phone number; SenderAlt carries the other form. A message from
        our own number is the owner, under any of our ids.
        """
        ids = {source.Sender.User, source.SenderAlt.User}
        if source.IsFromMe:
            ids |= self._own_ids()
        return {str(i) for i in ids if i}

    @staticmethod
    def _pending_in_chat(
        pending: dict[str, _PendingPrompt], sender_ids: set[str], chat_user: str, is_group: bool
    ) -> tuple[str, _PendingPrompt] | None:
        """The sender's unanswered prompt in this chat: (user_id, prompt), or None.

        A prompt sent to a group is answered in that group; one sent to a
        direct chat, in a direct chat.
        """
        chat = chat_user if is_group else None
        for user_id in sender_ids:
            prompt = pending.get(user_id)
            prompt_chat = prompt.chat[0] if prompt is not None and prompt.chat is not None else None
            if prompt is not None and not prompt.future.done() and prompt_chat == chat:
                return user_id, prompt
        return None

    @staticmethod
    def _message_text(msg: WAMessage) -> str:
        """Text or caption of a message, without downloading anything."""
        if msg.conversation:
            return msg.conversation
        for field in ("extendedTextMessage", "imageMessage", "documentMessage"):
            if msg.HasField(field):
                inner = getattr(msg, field)
                return (inner.text if field == "extendedTextMessage" else inner.caption) or ""
        return ""

    def _try_resolve_pending(self, msg: WAMessage, sender_ids: set[str], chat_user: str, is_group: bool) -> bool:
        """Resolve a pending approval or input with this message, before any gating.

        Handles a reaction on an approval prompt, and a text or caption answer
        from the requester in the chat the prompt went to. Returns True if the
        message was consumed.
        """
        if msg.HasField("reactionMessage"):
            return self._resolve_reaction(msg, sender_ids)
        text = self._message_text(msg)
        return bool(text) and self._resolve_pending_text(sender_ids, chat_user, is_group, text)

    def _resolve_reaction(self, msg: WAMessage, sender_ids: set[str]) -> bool:
        """Resolve an approval from a reaction on its prompt by the requester.

        Returns True if the reaction targets a pending prompt (consumed, even
        when ignored), False for any other reaction.
        """
        reaction = msg.reactionMessage
        target_id = str(getattr(reaction.key, "ID", "") or "")
        user_id = self._approval_prompt_ids.get(target_id) if target_id else None
        if not user_id:
            return False
        pending = self._pending_approvals.get(user_id)
        if pending is None or pending.future.done():
            return False
        if user_id not in sender_ids:
            logger.info(
                "WA approval: reaction from %s ignored, only %s can answer", ", ".join(sorted(sender_ids)), user_id
            )
            return True
        emoji = norm_emoji(reaction.text or "").strip()
        if not emoji:
            # Reaction removed.
            return True
        if emoji in self._REACTION_APPROVE or emoji in self._REACTION_DENY:
            decision = emoji in self._REACTION_APPROVE
            logger.info("WA approval %s by %s (reaction %s)", "granted" if decision else "denied", user_id, emoji)
            pending.future.set_result(decision)
            return True
        logger.info("WA approval: reaction %r from %s is not 👍/👎, ignored", emoji, user_id)
        return True

    def _resolve_pending_text(self, sender_ids: set[str], chat_user: str, is_group: bool, text: str) -> bool:
        """Resolve the sender's pending approval or input in this chat with *text*.

        Returns True if it resolved one. A message that isn't a yes/no answer
        leaves the approval pending and returns False, so ordinary group
        chatter goes through the gate. For an MCP client's prompt (one with a
        code) such a message may still answer the agent's pending question.
        """
        found = self._pending_in_chat(self._pending_approvals, sender_ids, chat_user, is_group)
        if found is not None:
            user_id, pending = found
            decision = self._parse_yes_no(
                text, max_words=self._GROUP_ANSWER_MAX_WORDS if is_group else None, code=pending.code
            )
            if decision is not None:
                logger.info("WA approval %s by %s (reply)", "granted" if decision else "denied", user_id)
                pending.future.set_result(decision)
                return True
            if pending.code is None:
                return False
        found = self._pending_in_chat(self._pending_inputs, sender_ids, chat_user, is_group)
        if found is not None:
            # Any next message from the requester in that chat answers the question.
            user_id, pending = found
            logger.info("WA input answered by %s", user_id)
            pending.future.set_result(text)
            return True
        return False

    async def _send_tracked(self, user_id: str, text: str) -> str | None:
        """Send a message and return the final chunk's WA message id (or None)."""
        if not self._client:
            from pincer.exceptions import ChannelNotConnectedError

            raise ChannelNotConnectedError("WhatsApp client not connected")
        jid = await self._jid_for(user_id)
        last_id: str | None = None
        for chunk in _split_whatsapp_message(text or ""):
            result = await self._client.send_message(jid, chunk)
            sid = getattr(result, "ID", None) if result is not None else None
            if sid is not None:
                last_id = str(sid)
            self._remember_pincer_message(result)
        return last_id

    def _remember_pincer_message(self, result: Any) -> None:
        """Record the id of a message Pincer sent.

        Its echo is then skipped as inbound (a prompt's echo must not answer
        the prompt), and group replies quoting it trigger.
        """
        sid = getattr(result, "ID", None) if result is not None else None
        if not sid:
            return
        sid = str(sid)
        if sid not in self._recent_sent_ids:
            while len(self._recent_sent_ids_order) >= self._max_recent_sent_ids:
                self._recent_sent_ids.discard(self._recent_sent_ids_order.popleft())
            self._recent_sent_ids_order.append(sid)
            self._recent_sent_ids.add(sid)
        if sid in self._pincer_message_ids:
            return
        while len(self._pincer_message_ids_order) >= self._max_pincer_message_ids:
            self._pincer_message_ids.discard(self._pincer_message_ids_order.popleft())
        self._pincer_message_ids_order.append(sid)
        self._pincer_message_ids.add(sid)

    # ── Progress reporting (tool_event_callback bridge) ─────

    async def notify_tool_event(
        self,
        phase: str,
        tool_name: str,
        arguments: dict[str, Any],
        user_id: str,
    ) -> None:
        """Surface live tool-execution progress in the user's chat.

        Maintains one in-place status bubble per user, edited on each "start".
        Also pings a COMPOSING presence so the phone shows "typing…".
        """
        if not self._client:
            return
        jid = await self._jid_for(user_id)
        try:
            await self._client.send_chat_presence(
                jid,
                ChatPresence.CHAT_PRESENCE_COMPOSING,
                ChatPresenceMedia.CHAT_PRESENCE_MEDIA_TEXT,
            )
        except Exception:
            logger.debug("WA presence notify failed", exc_info=True)

        if phase != "start":
            return

        args_preview = self._format_args_preview(arguments)
        status_text = f"🟡 Running `{tool_name}`" + (f" — {args_preview}" if args_preview else "…")

        state = self._progress.get(user_id)
        if state is None:
            try:
                msg_id = await self._send_tracked(user_id, status_text)
            except Exception:
                logger.debug("WA progress send failed", exc_info=True)
                return
            if msg_id is None:
                return
            self._progress[user_id] = {
                "id": msg_id,
                "jid": jid,
                "tools": [tool_name],
            }
            return

        state["tools"].append(tool_name)
        try:
            new_msg = _WAMessageProto()
            new_msg.conversation = status_text
            await self._client.edit_message(state["jid"], state["id"], new_msg)
        except Exception:
            logger.debug("WA progress edit failed", exc_info=True)

    async def _send_reply(self, client: Any, jid: Any, text: str) -> bool:
        """Send a turn's reply to the chat it came from. When that fails the user is told once, best
        effort, and False is returned: the turn's work is done and must not look unanswered."""
        try:
            for chunk in _split_whatsapp_message(text):
                self._remember_pincer_message(await client.send_message(jid, chunk))
            return True
        except Exception:
            logger.exception("WA reply could not be sent (%d chars)", len(text))
        try:
            self._remember_pincer_message(await client.send_message(jid, _REPLY_NOT_SENT_TEXT))
        except Exception:
            logger.warning("WA delivery notice could not be sent either", exc_info=True)
        return False

    async def _finalize_progress(self, user_id: str, *, failed: bool = False) -> None:
        """Mark the status message as done, or as failed, once the turn has been answered."""
        state = self._progress.pop(user_id, None)
        if not state or not self._client:
            return
        tools = state.get("tools") or []
        summary = f"⚠️ Stopped — {len(tools)} step(s)" if failed else f"✅ Done — {len(tools)} step(s)"
        try:
            new_msg = _WAMessageProto()
            new_msg.conversation = summary
            await self._client.edit_message(state["jid"], state["id"], new_msg)
        except Exception:
            logger.debug("WA progress finalize failed", exc_info=True)

    @staticmethod
    def _format_args_preview(arguments: dict[str, Any], max_len: int = 80) -> str:
        if not arguments:
            return ""
        try:
            parts = []
            for k, v in arguments.items():
                sv = str(v)
                if len(sv) > 40:
                    sv = sv[:40] + "…"
                parts.append(f"{k}={sv}")
            preview = ", ".join(parts)
        except Exception:
            return ""
        if len(preview) > max_len:
            preview = preview[:max_len] + "…"
        return preview

    # ── Lifecycle ────────────────────────────────

    _loop_started = False

    async def start(self, handler: MessageHandler) -> None:
        """Connect, waiting for a QR scan if no account is linked (`pincer whatsapp setup`).

        `pincer run` never waits for a scan: it goes through `WhatsAppLifecycle`.
        """
        await self.open(handler)
        await self.wait_ready(_WA_CONNECT_TIMEOUT)

    @property
    def _store(self) -> str:
        return self._settings.whatsapp_session_db.get_secret_value() or str(
            self._settings.data_dir / WHATSAPP_SQLITE_FILE
        )

    async def is_paired(self) -> bool | None:
        """Whether the session store holds the account to use; None if the store can't be read here.

        Reads the store only. Connecting also answers it: an unlinked client gets a QR code.
        """
        store, phone = self._store, self._settings.whatsapp_jid
        try:
            if phone:
                return await asyncio.to_thread(whatsapp_store.stored_device_jid, store, phone) is not None
            return bool(await asyncio.to_thread(whatsapp_store.stored_device_jids, store))
        except Exception as e:
            logger.warning("WhatsApp: cannot read the session store: %s", whatsapp_store.redact_store(str(e), store))
            return None

    @property
    def login_error(self) -> str | None:
        """Why WhatsApp ended or refused this client's login, and what to do about it."""
        return self._login_error

    @property
    def logged_out(self) -> bool:
        """True when the phone removed the linked device, so only a new pairing helps."""
        return self._logged_out

    @property
    def scanned(self) -> bool:
        """True once the phone accepted this pairing's QR code."""
        return self._paired_at is not None

    def pairing_seconds_left(self) -> float:
        """How much longer this pairing can still succeed; 0 or less when it is over."""
        if self._paired_at is not None:
            deadline = self._paired_at + _PAIRED_CONNECT_WAIT
        elif self.pairing_code is not None:
            deadline = self.pairing_code.expires_at + _QR_NEXT_GRACE
        else:
            deadline = self._opened_at + _QR_FIRST_WAIT
        return deadline - time.monotonic()

    async def open(self, handler: MessageHandler) -> None:
        """Create the client and start connecting, without waiting for the result (see `wait_ready`)."""
        self._handler = handler
        self._opened_at = time.monotonic()

        # Neonize sets event_global_loop lazily inside connect() (to the
        # running asyncio loop). Older versions pre-created a separate loop
        # that required a daemon-thread runner; keep that path as a no-op
        # safety net in case a future neonize reverts. Must resolve the
        # attribute through the module — `from X import Y` captures the
        # value at import time (None), missing later reassignments.
        loop = _neonize_events.event_global_loop if _neonize_events is not None else None
        if not WhatsAppChannel._loop_started and loop is not None and not loop.is_running():
            threading.Thread(
                target=loop.run_forever,
                daemon=True,
            ).start()
            WhatsAppChannel._loop_started = True
            logger.debug("Started neonize event_global_loop in daemon thread")

        store = self._store
        logger.info("WhatsApp session store: %s", whatsapp_store.describe_store(store))
        client_kwargs: dict[str, Any] = {"name": store}
        if is_postgres_url(store):
            # A SQLite store keeps neonize's default key (its path), so an
            # already-paired session resumes unchanged.
            client_kwargs["uuid"] = whatsapp_store.WA_SESSION_UUID
        phone = self._settings.whatsapp_jid
        if phone:
            # whatsmeow's GetDevice returns nil for an unknown JID, and
            # NewClient(nil) crashes the process in Go, so look it up first.
            try:
                device_jid = await asyncio.to_thread(whatsapp_store.stored_device_jid, store, phone)
            except Exception as e:
                raise RuntimeError(
                    f"WhatsApp store/connect failed: {whatsapp_store.redact_store(str(e), store)}"
                ) from None
            if device_jid:
                logger.info("WhatsApp: resuming stored account %s", phone)
                client_kwargs["jid"] = whatsapp_store.parse_device_jid(device_jid)
            else:
                logger.warning(
                    "WhatsApp: no stored session for %s — scan the QR code with that phone to pair it",
                    phone,
                )
                client_kwargs["new_device"] = True
        self._client = NewAClient(**client_kwargs)

        self._client.event.qr(self._on_qr)

        self._client.event(ConnectedEv)(self._on_connected)
        self._client.event(PairStatusEv)(self._on_pair_status)
        self._client.event(MessageEv)(self._on_message)
        self._client.event(ConnectFailureEv)(self._on_connect_failure)
        self._client.event(ClientOutdatedEv)(self._on_client_outdated)
        self._client.event(LoggedOutEv)(self._on_logged_out)
        self._client.event(TemporaryBanEv)(self._on_temporary_ban)
        self._client.event(StreamReplacedEv)(self._on_stream_replaced)
        self._client.event(StreamErrorEv)(self._on_stream_error)

        neonize_log.setLevel(logging.WARNING)
        for _name in ("whatsmeow", "whatsmeow.Client", "Whatsmeow", "Whatsmeow.Database"):
            logging.getLogger(_name).setLevel(logging.CRITICAL)

        # Wrap neonize's Event.execute so exceptions from the Go callback
        # thread become visible instead of being silently swallowed.
        original_execute = self._client.event.execute

        def _safe_execute(uuid: int, binary: int, size: int, code: int) -> None:
            try:
                original_execute(uuid, binary, size, code)
            except Exception:
                logger.exception("neonize Event.execute error (code=%d)", code)

        self._client.event.execute = _safe_execute  # type: ignore[assignment]

        logger.info("Connecting to WhatsApp...")
        self._connect_task = await self._client.connect()
        self._connect_watched = False

        # connect() assigns neonize's event_global_loop to the running loop.
        # If a separate loop is running in our daemon thread (older neonize),
        # poke it so it picks up any task create_task() just queued.
        loop = _neonize_events.event_global_loop if _neonize_events is not None else None
        if loop is not None and loop is not asyncio.get_running_loop():
            loop.call_soon_threadsafe(lambda: None)
            logger.info("event_global_loop healthy: running=%s, closed=%s", loop.is_running(), loop.is_closed())

    async def wait_ready(self, timeout: float | None, *, stop_at_qr: bool = False) -> None:
        """Wait until the client that `open` started is connected.

        Raises:
            WhatsAppTimeoutError: after `timeout` seconds; the client keeps trying.
            WhatsAppNotAuthorizedError: WhatsApp shows a QR code and `stop_at_qr` is set.
            RuntimeError: connecting or the login failed.
        """
        await self._wait_connected(self._connect_task, self._store, timeout, stop_at_qr=stop_at_qr)

        # Login-failure handlers set _login_error AND wake _connected so we
        # don't hang to the timeout. Surface the reason here instead.
        if self._login_error:
            raise RuntimeError(f"WhatsApp login failed: {self._login_error}")

    async def reset(self) -> None:
        """Drop the client, so that `open` can start another session, maybe for another account."""
        client, connect_task = self._client, self._connect_task
        self._client = self._connect_task = None
        if self._logged_out:
            # whatsmeow deletes the session right after reporting this; stopping
            # it before that would leave an account that looks linked.
            deadline = time.monotonic() + _UNLINK_TIMEOUT
            while await self.is_paired() and time.monotonic() < deadline:
                await asyncio.sleep(0.1)
        if client is not None:
            await self._discard_client(client, connect_task)
        self._connected.clear()
        self._login_error = None
        self._logged_out = False
        self._own_jid = self._own_jid_full = self._own_lid = None
        self.pairing_code = None
        self._qr_shown.clear()
        self._qr_count = 0
        self._paired_at = None
        self._reply_targets.clear()
        self._not_lids.clear()
        self._lids_checked.clear()
        self._progress.clear()

    @staticmethod
    async def _discard_client(client: Any, connect_task: Any) -> None:
        # Late events of this client must not be taken for the next one's.
        with contextlib.suppress(Exception):
            client.event.list_func.clear()
            client.event.qr(_ignore_qr)
        try:
            # Not disconnect(): only stop() ends a connect call that is still waiting for a scan.
            await asyncio.wait_for(client.stop(), timeout=_CLIENT_STOP_TIMEOUT)
        except Exception as e:
            logger.warning("WhatsApp client stop error: %s", e)
        # neonize stops the session again when the client object is garbage
        # collected, by its key: that would stop the next client, which has the same one.
        finalizer = getattr(client, "_stop_finalizer", None)
        if isinstance(finalizer, weakref.finalize):
            finalizer.detach()
        if isinstance(connect_task, asyncio.Future):
            _, running = await asyncio.wait({connect_task}, timeout=_CLIENT_STOP_TIMEOUT)
            if running:
                logger.warning("WhatsApp: the previous client is still shutting down")

    async def _wait_connected(
        self, connect_task: Any, store: str, timeout: float | None, *, stop_at_qr: bool = False
    ) -> None:
        """Wait for Connected (or a login failure), failing fast if neonize's
        connect task dies first — that is how Go reports a bad store URL, an
        unwritable session file or a missing schema."""
        waiter = asyncio.ensure_future(self._connected.wait())
        qr_waiter = asyncio.ensure_future(self._qr_shown.wait()) if stop_at_qr else None
        watched: set[asyncio.Future[Any]] = {waiter} if qr_waiter is None else {waiter, qr_waiter}
        if isinstance(connect_task, asyncio.Future):
            watched.add(connect_task)
        try:
            done, _ = await asyncio.wait(watched, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        finally:
            waiter.cancel()
            if qr_waiter is not None:
                qr_waiter.cancel()
        if waiter in done:
            self._watch_connect_task(connect_task, store)
            return
        if connect_task in done:
            exc = None if connect_task.cancelled() else connect_task.exception()
            if exc is None:
                # A clean exit may be a login failure whose LoggedOut /
                # ConnectFailure handler is still queued via
                # call_soon_threadsafe; give it a moment to record the reason.
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._connected.wait(), timeout=_WA_LOGIN_ERROR_GRACE)
                if self._login_error:
                    return  # wait_ready() raises "WhatsApp login failed: …"
            reason = whatsapp_store.redact_store(str(exc), store) if exc else "the client stopped before connecting"
            if is_postgres_url(store) and '"whatsmeow_version" does not exist' in reason:
                # What a missing (or unusable) search_path schema looks like.
                schema = whatsapp_store.search_path_of(store) or "public"
                reason += f" (does schema {schema!r} exist, and may this role use and create in it?)"
            raise RuntimeError(f"WhatsApp store/connect failed: {reason}") from None
        # Still running: log a later failure (redacted) instead of letting
        # asyncio report "exception never retrieved" with the raw URL.
        self._watch_connect_task(connect_task, store)
        if qr_waiter is not None and qr_waiter in done:
            raise WhatsAppNotAuthorizedError("WhatsApp is not authorized")
        raise WhatsAppTimeoutError("WhatsApp connection timed out. Did you scan the QR code?")

    def _watch_connect_task(self, connect_task: Any, store: str) -> None:
        if isinstance(connect_task, asyncio.Future) and not self._connect_watched:
            self._connect_watched = True
            connect_task.add_done_callback(lambda t: self._log_connect_task_end(t, store))

    @staticmethod
    def _log_connect_task_end(task: asyncio.Future[Any], store: str) -> None:
        if not task.cancelled() and task.exception() is not None:
            logger.error("WhatsApp client stopped: %s", whatsapp_store.redact_store(str(task.exception()), store))

    async def stop(self) -> None:
        if self._client:
            try:
                await asyncio.wait_for(self._client.disconnect(), timeout=5.0)
            except Exception as e:
                logger.warning("WhatsApp disconnect error: %s", e)
        loop = _neonize_events.event_global_loop if _neonize_events is not None else None
        # Only stop if it's a separate loop we started in a daemon thread.
        # In current neonize, this is the running asyncio loop — stopping it
        # would kill the caller.
        if loop is not None and loop.is_running() and loop is not asyncio.get_running_loop():
            loop.call_soon_threadsafe(loop.stop)
            await asyncio.sleep(0.2)
        logger.info("WhatsApp channel stopped")

    async def _jid_for(self, user_id: str) -> Any:
        """Build a JID to send to.

        Honors, in order:
          1. An explicit "user@server" in user_id (e.g. "207855026221128@lid").
          2. The group whose message from this user the current task is
             handling (see _active_group).
          3. A server learned from an inbound message from this user.
          4. "@lid", when whatsmeow's store maps user_id as a LID to a phone.
          5. The neonize default server (s.whatsapp.net).

        Steps 3 and 4 are load-bearing for LIDs: a LID only resolves on "@lid",
        so build_jid(lid_user) defaults to "@s.whatsapp.net" and WA returns
        "no LID found". Step 4 covers sends with no inbound message this run
        (scheduler, notifications) to an identity stored under its LID.
        """
        if "@" in user_id:
            user, server = user_id.split("@", 1)
            return build_jid(user, server)
        target = self._active_group_for(user_id) or self._reply_targets.get(user_id)
        if target is not None:
            user, server = target
            return build_jid(user, server)
        if self._client is not None and user_id not in self._not_lids:
            try:
                pn = await self._pn_for_lid(self._client, build_jid(user_id, "lid"))
            except Exception:
                # Not cached: the next send looks it up again.
                logger.debug("WA get_pn_from_lid failed for %s", user_id, exc_info=True)
                return build_jid(user_id)
            if pn:
                self._reply_targets[user_id] = (user_id, "lid")
                return build_jid(user_id, "lid")
            # A LID the store learns later arrives with a message (DM or
            # group), which sets step 3 and clears this.
            self._not_lids.add(user_id)
        return build_jid(user_id)

    async def send(self, user_id: str, text: str, **kwargs: Any) -> None:
        if not self._client:
            from pincer.exceptions import ChannelNotConnectedError

            raise ChannelNotConnectedError("WhatsApp client not connected")

        jid = await self._jid_for(user_id)
        for chunk in _split_whatsapp_message(text or ""):
            self._remember_pincer_message(await self._client.send_message(jid, chunk))
        logger.debug("WhatsApp message sent to %s (%d chars)", user_id, len(text))

    async def send_photo(self, user_id: str, url: str, caption: str = "") -> None:
        """Send a photo (URL, local path, or bytes) inline in the chat."""
        if not self._client:
            from pincer.exceptions import ChannelNotConnectedError

            raise ChannelNotConnectedError("WhatsApp client not connected")
        jid = await self._jid_for(user_id)
        self._remember_pincer_message(await self._client.send_image(jid, url, caption=caption or None))

    async def send_photo_from_bytes(
        self,
        user_id: str,
        data: bytes,
        mimetype: str = "image/png",
        caption: str = "",
    ) -> None:
        """Send a photo supplied as raw bytes."""
        if not self._client:
            from pincer.exceptions import ChannelNotConnectedError

            raise ChannelNotConnectedError("WhatsApp client not connected")
        jid = await self._jid_for(user_id)
        self._remember_pincer_message(await self._client.send_image(jid, data, caption=caption or None))

    async def send_file(self, user_id: str, file_path: str, caption: str = "") -> None:
        """Send a file as a WhatsApp document."""
        if not self._client:
            from pincer.exceptions import ChannelNotConnectedError

            raise ChannelNotConnectedError("WhatsApp client not connected")
        import mimetypes

        p = Path(file_path)
        filename = p.name
        mime, _ = mimetypes.guess_type(filename)
        jid = await self._jid_for(user_id)
        result = await self._client.send_document(
            jid,
            file_path,
            caption=caption or None,
            filename=filename,
            mimetype=mime or "application/octet-stream",
        )
        self._remember_pincer_message(result)

    async def send_animation(self, user_id: str, url: str, caption: str = "") -> None:
        """Send a GIF/animation — delivered as a looping video on WhatsApp."""
        if not self._client:
            from pincer.exceptions import ChannelNotConnectedError

            raise ChannelNotConnectedError("WhatsApp client not connected")
        jid = await self._jid_for(user_id)
        try:
            result = await self._client.send_video(
                jid,
                url,
                caption=caption or None,
                gifplayback=True,
                is_gif=True,
            )
        except Exception:
            logger.exception("send_animation failed, falling back to image")
            result = await self._client.send_image(jid, url, caption=caption or None)
        self._remember_pincer_message(result)

    # ── Event Handlers ───────────────────────────

    async def _on_qr(self, _client: NewAClient, qr_data: bytes) -> None:
        """Keep the QR code WhatsApp issued (raw payload); each one replaces the last."""
        lifetime = _QR_NEXT_TTL if self._qr_count else _QR_FIRST_TTL
        self._qr_count += 1
        self.pairing_code = PairingCode(qr_data, time.monotonic() + lifetime)
        self._qr_shown.set()
        if self.on_qr is not None:
            self.on_qr(self.pairing_code)

    async def _on_connected(self, client: NewAClient, _event: ConnectedEv) -> None:
        me = await client.get_me()
        self._own_jid = me.JID.User
        self._own_jid_full = Jid2String(me.JID)
        # Known up front so @-picker mentions in LID-addressed groups match
        # before the owner has sent anything; outgoing messages stay a fallback.
        if me.HasField("LID") and me.LID.User:
            self._own_lid = me.LID.User
        expected = self._settings.whatsapp_jid
        if expected and self._own_jid != expected:
            logger.error(
                "WhatsApp: PINCER_WHATSAPP_JID is %s but the paired account is %s — "
                "the QR code was scanned with a different phone",
                expected,
                self._own_jid,
            )
            # Set before waking _connected so wait_ready() sees it and fails.
            self._login_error = (
                f"paired account {self._own_jid} but PINCER_WHATSAPP_JID is {expected} — "
                "unlink the device in WhatsApp → Linked devices and re-pair with the right phone"
            )
        self._connected.set()
        logger.info(
            "WhatsApp connected — own_jid=%r  full_jid=%s  own_lid=%r",
            self._own_jid,
            self._own_jid_full,
            self._own_lid,
        )

    async def _on_pair_status(self, _client: NewAClient, event: PairStatusEv) -> None:
        error = str(getattr(event, "Error", "") or "")
        if error:
            await self._record_login_failure("pairing_failed", error)
            return
        self._paired_at = time.monotonic()
        logger.info("WhatsApp paired: %s", Jid2String(event.ID))

    # ── Login-failure surface ────────────────────
    # Neonize otherwise prints a bare `Login event: <reason>` line to stdout
    # and lets start() hang to its timeout. These handlers turn each
    # reason into an actionable ERROR log and unblock start() so it can raise.

    async def _record_login_failure(self, reason_name: str, action: str) -> None:
        logger.error(
            "WhatsApp login failed reason=%s neonize=%s action=%s",
            reason_name,
            _NEONIZE_VERSION,
            action,
        )
        self._login_error = f"{reason_name}: {action}"
        self._logged_out = reason_name == "logged_out"
        self._connected.set()
        if self.on_login_failure is not None:
            await self.on_login_failure()

    async def _on_connect_failure(self, _client: NewAClient, event: ConnectFailureEv) -> None:
        reason_val = int(getattr(event, "Reason", 0) or 0)
        name, action = _WA_CONNECT_FAILURE_REMEDIATION.get(
            reason_val,
            ("connect_failure", "See neonize/whatsmeow release notes; upgrade neonize first."),
        )
        await self._record_login_failure(name, action)

    async def _on_client_outdated(self, _client: NewAClient, _event: ClientOutdatedEv) -> None:
        await self._record_login_failure("client_outdated", _WA_CLIENT_OUTDATED_ACTION)

    async def _on_temporary_ban(self, _client: NewAClient, _event: TemporaryBanEv) -> None:
        await self._record_login_failure("temp_banned", _WA_TEMP_BANNED_ACTION)

    async def _on_stream_replaced(self, _client: NewAClient, _event: StreamReplacedEv) -> None:
        await self._record_login_failure("stream_replaced", _WA_STREAM_REPLACED_ACTION)

    async def _on_logged_out(self, _client: NewAClient, _event: LoggedOutEv) -> None:
        await self._record_login_failure("logged_out", _WA_LOGGED_OUT_ACTION)

    async def _on_stream_error(self, _client: NewAClient, event: StreamErrorEv) -> None:
        code = getattr(event, "Code", "") or "unknown"
        logger.error(
            "WhatsApp stream error code=%s neonize=%s — reconnect may be required",
            code,
            _NEONIZE_VERSION,
        )

    # Skip messages older than this (seconds) — filters history-sync flood
    _MAX_MESSAGE_AGE = 120

    def _is_self_chat(self, chat_user: str) -> bool:
        """Return True when the chat is with the owner (self-chat).

        Compares against the phone-based JID, the full JID string, and
        the owner's LID (Linked Identity) if it has been learned.
        """
        if not self._own_jid:
            return False
        if chat_user == self._own_jid:
            return True
        if self._own_jid_full and chat_user in self._own_jid_full:
            return True
        return bool(self._own_lid and chat_user == self._own_lid)

    async def _sender_is_guest(self, sender_phone: str, chat_user: str) -> bool:
        """True only if every LID/phone candidate for this sender is unmapped.

        On LID-based WhatsApp accounts sender_phone may be a LID while chat_user
        carries the phone-number form of the same peer (or vice versa) — mirrors
        IdentityMiddleware's OR-across-candidates resolution (middleware.py) so a
        contact mapped under either form is never rejected here before reaching
        the middleware that would otherwise back-link their LID.
        """
        if self._identity is None:
            return False
        candidates = list(dict.fromkeys(c for c in (sender_phone, chat_user) if c))
        for candidate in candidates:
            if not await self._identity.is_guest(ChannelType.WHATSAPP, candidate):
                return False
        return True

    @staticmethod
    async def _pn_for_lid(client: NewAClient, lid_jid: Any) -> str | None:
        """The phone number whatsmeow's store maps this LID JID to, or None.

        None means the store has no mapping. A failed lookup (store error,
        client not connected) raises, so callers can retry it.
        """
        pn = await client.get_pn_from_lid(lid_jid)
        user = getattr(pn, "User", "")
        return str(user) if user else None

    async def _sender_pn(self, client: NewAClient, source: Any) -> str | None:
        """The phone number behind a LID sender, or None when it is unknown.

        whatsmeow puts the PN JID in SenderAlt for LID-addressed messages, and
        stores the LID↔PN mapping on receive; the store is the fallback.
        """
        alt = source.SenderAlt
        if alt.User and alt.Server == "s.whatsapp.net":
            return str(alt.User)
        return await self._pn_for_lid(client, source.Sender)

    async def _promote_sender(self, client: NewAClient, source: Any) -> None:
        """Swap a contact's phone placeholder for their LID, once per run.

        A contact seeded by phone before whatsmeow knew their LID is stored
        under the phone; this runs before the guest gate so that it and
        IdentityMiddleware find them by LID. SenderAlt is the sender's own
        phone, in groups too, never the group JID. The phone is not offered as
        an alt_user_id: the middleware would link it back.

        Concurrent first messages share one lookup. A LID is only marked done
        once its phone was found and promotion ran, so a message without
        SenderAlt, a store miss, or a failure is retried on the next message.
        """
        lid = source.Sender.User
        if self._identity is None or source.Sender.Server != "lid" or not lid or lid in self._lids_checked:
            return
        check = self._lid_checks.get(lid)
        if check is None:
            check = asyncio.ensure_future(self._check_lid(client, source, lid))
            self._lid_checks[lid] = check
            check.add_done_callback(lambda _t: self._lid_checks.pop(lid, None))
        await asyncio.shield(check)

    async def _check_lid(self, client: NewAClient, source: Any, lid: str) -> None:
        try:
            pn = await self._sender_pn(client, source)
        except Exception:
            # Retried on the sender's next message; this one is still routed.
            logger.debug("WA get_pn_from_lid failed for %s", lid, exc_info=True)
            return
        if not pn or self._identity is None:
            return
        try:
            await self._identity.promote_channel_id(ChannelType.WHATSAPP, lid, [pn])
        except Exception:
            # Retried on the sender's next message; this one is still routed.
            logger.exception("WA: promoting %s to its LID failed", pn)
            return
        self._lids_checked.add(lid)

    async def _on_message(self, client: NewAClient, event: MessageEv) -> None:
        """Route incoming WhatsApp messages to the handler callback."""
        try:
            info = event.Info
            msg_id = info.ID

            # Echo prevention: skip messages Pincer itself just sent.
            if msg_id and str(msg_id) in self._recent_sent_ids:
                self._recent_sent_ids.discard(str(msg_id))
                logger.debug("WA skip: echo of our own message %s", msg_id)
                return

            msg = event.Message
            source = info.MessageSource

            Jid2String(source.Sender)
            chat_jid = Jid2String(source.Chat)
            is_group = source.IsGroup
            is_from_me = source.IsFromMe
            sender_phone = source.Sender.User
            chat_user = source.Chat.User

            # Learn the owner's LID from outgoing messages.  For
            # is_from_me messages the sender is always the owner; if the
            # sender JID uses the "lid" server, its User part is the
            # owner's LID which we store for self-chat detection.
            if is_from_me and not self._own_lid:
                sender_server = source.Sender.Server
                if sender_server == "lid":
                    self._own_lid = sender_phone
                    logger.info("WA learned owner LID from sender: %s", self._own_lid)

            # Remember where to reply to this sender. Mirrors what the handler-
            # reply path at the bottom of this function uses (chat JID), so
            # approval/input prompts route to the same place. A group is never
            # remembered: it only applies while its message is handled (see
            # _active_group). A LID sender's own DM address is learned from
            # group messages too, so a contact who only writes in groups still
            # gets reminders on "@lid".
            chat_server = source.Chat.Server
            if sender_phone and chat_user and chat_server and not is_group:
                self._reply_targets[sender_phone] = (chat_user, chat_server)
            elif not is_from_me and source.Sender.Server == "lid" and sender_phone:
                self._reply_targets[sender_phone] = (sender_phone, "lid")
                self._not_lids.discard(sender_phone)

            msg_type = getattr(info, "Type", None) or "unknown"
            logger.info(
                "[WA] msg in | from_me=%s group=%s chat=%s type=%s",
                is_from_me,
                is_group,
                chat_jid,
                msg_type,
            )

            # Rule 1: Ignore status broadcasts.
            if "status@broadcast" in chat_jid:
                logger.debug("WA skip: status broadcast")
                return

            # Filter out old history-sync messages.
            # Neonize may report timestamps in seconds or milliseconds.
            msg_ts = info.Timestamp.seconds if hasattr(info.Timestamp, "seconds") else int(info.Timestamp)
            if msg_ts > 1_000_000_000_000:
                msg_ts = msg_ts // 1000
            now = int(time.time())
            age = now - msg_ts
            if age > self._MAX_MESSAGE_AGE:
                logger.info("WA skip old message (age=%ds, limit=%ds)", age, self._MAX_MESSAGE_AGE)
                return

            is_self_chat = not is_group and is_from_me and self._is_self_chat(chat_user)
            if is_from_me and not is_group and not is_self_chat:
                # Rule 3: Outgoing DM to someone else → always ignore.
                logger.debug("WA skip: outgoing message to %s → ignoring", chat_jid)
                return

            # Defensive unwrap: the Go library should unwrap these, but
            # if for any reason the raw wrapper arrives, extract the inner
            # message so content checks find the actual text/media.
            msg = self._unwrap_message(msg)

            # Answers to a pending approval or question, before the group gate:
            # a plain "yes" or a reaction carries no trigger word, and only the
            # requester can answer, in the chat the prompt went to.
            sender_ids = self._sender_ids(source)
            if self._try_resolve_pending(msg, sender_ids, chat_user, is_group):
                return
            awaiting_answer = any(
                self._pending_in_chat(pending, sender_ids, chat_user, is_group)
                for pending in (self._pending_approvals, self._pending_inputs)
            )
            incoming: IncomingMessage | None = None
            if awaiting_answer and not self._message_text(msg) and self._has_supported_content(msg):
                # A voice note's answer is only readable once transcribed, and
                # the group gate would drop it for lacking a trigger word.
                incoming = await self._extract_message(client, event, sender_phone, chat_jid, msg)
                if incoming is not None and self._resolve_pending_text(sender_ids, chat_user, is_group, incoming.text):
                    return

            # Rule 2: Self-chat — owner messages themselves → process.
            if is_self_chat:
                logger.info("WA routing: self-chat (chat_user=%s own_jid=%s)", chat_user, self._own_jid)
            elif is_group:
                # Rule 4: Group — only process if a trigger word is used, the
                # message replies to the bot (whatsapp_group_trigger_on_reply,
                # not counted for our own number), or the bot is @mentioned and
                # whatsapp_group_trigger_on_mention is on.
                # This also covers the owner's own messages when Pincer is linked
                # to the owner's own WhatsApp number (is_from_me=True): previously
                # Rule 3 dropped these unconditionally, so the owner could never
                # summon Pincer in a group the way any other member could.
                if not self._is_addressed_in_group(msg, from_me=is_from_me):
                    if self._pending_in_chat(self._pending_approvals, sender_ids, chat_user, is_group):
                        logger.info(
                            "WA skip: group message from %s while their approval is pending (not a yes/no answer)",
                            sender_phone,
                        )
                    return
                if is_from_me:
                    # Unambiguously the owner — bypass the guest gate, which
                    # exists to vet other senders, not the owner.
                    logger.info("WA routing: group mention (from owner's own number)")
                else:
                    await self._promote_sender(client, source)
                    # Rule 4a: Guest gate, keyed on the sender (not the chat/group).
                    # whatsapp_self_chat_only is deliberately not consulted here —
                    # its docstring says group mentions work regardless of that flag.
                    # No fail-closed-without-map here: pre-PR groups had no allowlist
                    # at all (just the @mention requirement), so a no-op when no
                    # identity map is configured is not a regression for groups.
                    # chat_user is the group JID here, not a peer identity form —
                    # passing it as a candidate would ask whether the GROUP is
                    # mapped, and a mapped member posting once back-links the group
                    # JID onto their identity (see alt_user_ids below), which would
                    # then let every other unmapped member through.
                    if not self._settings.whatsapp_guests_allowed and await self._sender_is_guest(sender_phone, ""):
                        logger.info(
                            "WA skip: group message from %s not in identity map (guest)",
                            sender_phone,
                        )
                        return
                    logger.info("WA routing: group mention")
            else:
                # Rule 5: Incoming DM — only process if not self-chat-only and not a guest.
                if self._settings.whatsapp_self_chat_only:
                    logger.info("WA skip: incoming DM from %s (self-chat-only mode)", sender_phone)
                    return
                await self._promote_sender(client, source)
                if not self._settings.whatsapp_guests_allowed:
                    if self._identity is None or not await self._identity.gated():
                        # Unlike Telegram/Signal, WhatsApp DMs fail CLOSED without a
                        # map: pre-PR the removed PINCER_WHATSAPP_DM_ALLOWLIST rejected
                        # all DMs by default when empty, so a no-op-without-config guest
                        # gate here would silently flip that default open on upgrade.
                        # See whatsapp_guests_allowed docstring (config/channels.py).
                        logger.info(
                            "WA skip: DM from %s rejected (no identity map configured, guests not allowed)",
                            sender_phone,
                        )
                        return
                    if await self._sender_is_guest(sender_phone, chat_user):
                        logger.info("WA skip: DM from %s not in identity map (guest)", sender_phone)
                        return
                logger.info("WA routing: DM from %s", sender_phone)

            if not self._has_supported_content(msg):
                set_fields = self._message_set_fields(msg)
                logger.info(
                    "WA skip: no supported content; set fields: %s",
                    set_fields or "(none)",
                )
                return

            if incoming is None:
                incoming = await self._extract_message(client, event, sender_phone, chat_jid, msg)
            if incoming is None:
                logger.warning(
                    "WA skip: unsupported message type from %s (check debug for message type)",
                    sender_phone,
                )
                return

            # A message to Pincer while its approval prompt in this chat is
            # unanswered re-asks, rather than starting a second agent run. Not
            # for an MCP client's prompt: the user didn't start it, so their
            # message goes to the agent as usual.
            waiting = self._pending_in_chat(self._pending_approvals, sender_ids, chat_user, is_group)
            if waiting is not None and waiting[1].code is None:
                self._remember_pincer_message(
                    await client.send_message(
                        build_jid(chat_user, source.Chat.Server),
                        "Please reply *yes* or *no*.",
                    )
                )
                return

            # Expose both sender JID user and chat JID user as candidates.
            # On LID-based accounts sender_phone is a LID; chat_user may be
            # the phone-number JID. IdentityMiddleware tries both in order.
            # Groups excluded: chat_user is the group JID there, not an alias
            # of the sender, and IdentityMiddleware back-links unresolved
            # candidates onto whoever matched — feeding it the group JID would
            # persist the group as one of the sender's WhatsApp identities.
            if chat_user and chat_user != sender_phone and not is_group:
                incoming.alt_user_ids = [chat_user]

            logger.info(
                "WhatsApp message from %s (media=%s, self_chat=%s, text=%.60r)",
                sender_phone,
                incoming.media_type or "text",
                is_self_chat,
                incoming.text,
            )

            if self._handler:
                token = _active_group.set((sender_phone, (chat_user, chat_server))) if is_group else None
                failed = False
                try:
                    response = await self._handler(incoming)
                except Exception:
                    logger.exception("Agent error for WhatsApp user %s", sender_phone)
                    failed = True
                    response = TURN_FAILED_TEXT
                finally:
                    if token is not None:
                        _active_group.reset(token)
                if response:
                    reply_jid = build_jid(chat_user, source.Chat.Server)
                    if await self._send_reply(client, reply_jid, response):
                        logger.debug("WA reply sent to %s (%d chars)", chat_jid, len(response))
                    else:
                        failed = True
                else:
                    # The message answered a question an agent tool is waiting on: that turn replies
                    logger.debug("WA handler returned empty response")
                await self._finalize_progress(sender_phone, failed=failed)
            else:
                logger.warning("WA no handler registered")

        except Exception:
            logger.exception("WhatsApp message handler error")

    # ── Message Extraction ───────────────────────

    @staticmethod
    def _unwrap_message(msg: WAMessage) -> WAMessage:
        """Unwrap wrapper protobuf types to reach the actual content.

        Whatsmeow normally unwraps these before delivery, but as a safety
        net we handle them here in case the raw wrapper leaks through.
        """
        _wrapper_fields = (
            "deviceSentMessage",
            "ephemeralMessage",
            "viewOnceMessage",
            "viewOnceMessageV2",
            "viewOnceMessageV2Extension",
            "documentWithCaptionMessage",
            "editedMessage",
        )
        for field in _wrapper_fields:
            if msg.HasField(field):
                wrapper = getattr(msg, field)
                if wrapper.HasField("message"):
                    inner = wrapper.message
                    logger.info("WA unwrapped %s", field)
                    return WhatsAppChannel._unwrap_message(inner)
        return msg

    def _has_supported_content(self, msg: WAMessage) -> bool:
        """Return True if the message has at least one content type we handle."""
        if msg.conversation:
            return True
        if msg.HasField("extendedTextMessage"):
            return True
        if msg.HasField("imageMessage") and msg.imageMessage.mimetype:
            return True
        if msg.HasField("audioMessage") and msg.audioMessage.mimetype:
            return True
        return bool(msg.HasField("documentMessage") and msg.documentMessage.mimetype)

    @staticmethod
    def _message_set_fields(msg: WAMessage) -> list[str]:
        """Return list of Message field names that are actually set. For debug logging."""
        string_fields = ("conversation",)
        message_fields = (
            "extendedTextMessage",
            "imageMessage",
            "audioMessage",
            "documentMessage",
            "protocolMessage",
            "senderKeyDistributionMessage",
            "reactionMessage",
            "stickerMessage",
            "viewOnceMessage",
            "messageHistoryBundle",
            "messageHistoryNotice",
            "deviceSentMessage",
        )
        result = [f for f in string_fields if getattr(msg, f, "")]
        result.extend(f for f in message_fields if msg.HasField(f))
        return result

    async def _extract_message(
        self,
        client: NewAClient,
        event: MessageEv,
        sender_phone: str,
        chat_jid: str,
        msg: WAMessage | None = None,
    ) -> IncomingMessage | None:
        if msg is None:
            msg = event.Message
        msg_id = event.Info.ID

        if msg.conversation:
            return IncomingMessage(
                user_id=sender_phone,
                channel="whatsapp",
                text=msg.conversation,
                channel_type=ChannelType.WHATSAPP,
                reply_to_message_id=msg_id,
            )

        if msg.HasField("extendedTextMessage"):
            text = getattr(msg.extendedTextMessage, "text", None) or ""
            return IncomingMessage(
                user_id=sender_phone,
                channel="whatsapp",
                text=text,
                channel_type=ChannelType.WHATSAPP,
                reply_to_message_id=msg_id,
            )

        if msg.HasField("imageMessage") and msg.imageMessage.mimetype:
            image_data = await client.download_any(msg)
            return IncomingMessage(
                user_id=sender_phone,
                channel="whatsapp",
                text=msg.imageMessage.caption or "[Image received]",
                images=[(image_data, msg.imageMessage.mimetype or "image/jpeg")],
                channel_type=ChannelType.WHATSAPP,
                media_type="image",
                media_data=image_data,
                media_mimetype=msg.imageMessage.mimetype or "image/jpeg",
            )

        if msg.HasField("audioMessage") and msg.audioMessage.mimetype:
            audio_data = await client.download_any(msg)
            transcription = await self._transcribe_audio(audio_data)
            return IncomingMessage(
                user_id=sender_phone,
                channel="whatsapp",
                text=transcription or "[Voice note - transcription failed]",
                voice_data=audio_data,
                voice_mime=msg.audioMessage.mimetype or "audio/ogg",
                channel_type=ChannelType.WHATSAPP,
                media_type="audio",
                media_data=audio_data,
                media_mimetype=msg.audioMessage.mimetype or "audio/ogg",
                is_voice_note=True,
            )

        if msg.HasField("documentMessage") and msg.documentMessage.mimetype:
            doc_data = await client.download_any(msg)
            filename = msg.documentMessage.fileName or "document"
            mime = msg.documentMessage.mimetype or "application/octet-stream"
            caption = msg.documentMessage.caption or ""
            label = f"[Document: {filename}]"
            return IncomingMessage(
                user_id=sender_phone,
                channel="whatsapp",
                text=f"{caption}\n\n{label}" if caption else label,
                files=[(doc_data, mime, filename)],
                channel_type=ChannelType.WHATSAPP,
                media_type="document",
                media_data=doc_data,
                media_mimetype=mime,
                media_filename=filename,
            )

        set_fields = self._message_set_fields(msg)
        logger.debug(
            "WA extract skipped: no supported content (set fields: %s) from %s",
            set_fields or "(none)",
            sender_phone,
        )
        return None

    async def _transcribe_audio(self, audio_data: bytes) -> str | None:
        """Transcribe voice note using the existing Whisper tool."""
        try:
            from pincer.tools.builtin.transcribe import transcribe_voice

            api_key = self._settings.openai_api_key.get_secret_value()
            if not api_key:
                return None
            return await transcribe_voice(audio_data, "audio/ogg", api_key)
        except ImportError:
            logger.warning("Transcription unavailable: transcribe module not found")
            return None
        except Exception as e:
            logger.error("Transcription failed: %s", e)
            return None

    # ── Group Trigger Detection ──────────────────

    def _is_addressed_in_group(self, msg: WAMessage, *, from_me: bool = False) -> bool:
        """True if a group message triggers Pincer; logs why when it doesn't.

        ``from_me`` marks a message sent from our own number. On a shared
        personal number, Pincer's answers and the person's own messages carry
        the same identity, so a reply from our number to our number is the
        person commenting on Pincer's answer (or their own message), not a
        prompt; only trigger words and mentions count for it.
        """
        # Text-bearing payloads: plain text, and captioned media the extract
        # path forwards to the agent (image and document captions). Video has
        # no content path, so its caption must not pass the gate.
        text = msg.conversation or ""
        ctx = None
        if msg.HasField("extendedTextMessage"):
            text = msg.extendedTextMessage.text or ""
            if msg.extendedTextMessage.HasField("contextInfo"):
                ctx = msg.extendedTextMessage.contextInfo
        else:
            for field in ("imageMessage", "documentMessage"):
                if msg.HasField(field):
                    media = getattr(msg, field)
                    text = media.caption or ""
                    if media.HasField("contextInfo"):
                        ctx = media.contextInfo
                    break

        # Trigger words apply either way; replies are on by default, mentions opt-in.
        if matches_group_trigger(text, self._settings.whatsapp_group_trigger):
            return True
        # Log only once the message is skipped, so a reply that also carries a
        # trigger word or mention doesn't log a misleading skip.
        skip_reason = "group message without trigger word, mention or reply"
        if self._replies_to_self(ctx):
            if from_me:
                skip_reason = "group reply from our own number ignored, use a trigger word"
            elif self._settings.whatsapp_group_trigger_on_reply:
                return True
            else:
                skip_reason = "group reply ignored, PINCER_WHATSAPP_GROUP_TRIGGER_ON_REPLY is off"
        if self._mentions_self(text, ctx):
            if self._settings.whatsapp_group_trigger_on_mention:
                return True
            skip_reason = "group @-mention ignored, PINCER_WHATSAPP_GROUP_TRIGGER_ON_MENTION is off"
        logger.debug("WA skip: %s", skip_reason)
        return False

    def _own_ids(self) -> set[str]:
        # The @-picker inserts the phone number in classic groups and the LID
        # in LID-addressed groups, so accept either of our own identifiers.
        return {own_id for own_id in (self._own_jid, self._own_lid) if own_id}

    def _replies_to_self(self, ctx: Any) -> bool:
        # A quoting message carries the quoted message's id in
        # ContextInfo.stanzaID. Match it against what Pincer itself sent, not
        # the quoted author: on a shared personal number the author id is also
        # the person, and members replying to the person must not reach Pincer.
        if ctx is None or not ctx.stanzaID:
            return False
        return str(ctx.stanzaID) in self._pincer_message_ids

    def _mentions_self(self, text: str, ctx: Any) -> bool:
        own_ids = self._own_ids()

        if ctx is not None and ctx.mentionedJID:
            for jid in ctx.mentionedJID:
                # Compare the user part exactly: a substring test also fires on
                # any longer number that happens to contain ours.
                if str(jid).split("@", 1)[0].split(":", 1)[0] in own_ids:
                    return True

        return any(re.search(rf"(?<!\d){re.escape(own_id)}(?!\d)", text) for own_id in own_ids)
