"""
Telegram channel implementation using aiogram 3.x.

Features:
- Text messages, voice notes, images, documents
- Typing indicator while agent thinks
- User allowlist
- Long message splitting at paragraph boundaries
- Markdown -> Telegram HTML formatting
"""

from __future__ import annotations

import asyncio
import contextlib
import html
import io
import logging
import time
import uuid
from typing import TYPE_CHECKING, Any

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatAction, ParseMode
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

from pincer.channels.base import TURN_FAILED_TEXT, BaseChannel, ChannelType, IncomingMessage, MessageHandler
from pincer.channels.group_trigger import matches_group_trigger
from pincer.channels.telegram_formatters import markdown_to_telegram_html
from pincer.core.approval import ApprovalOutcome, await_decision

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from aiogram.types import Message

    from pincer.config import Settings
    from pincer.core.identity import IdentityResolver

logger = logging.getLogger(__name__)

MAX_TELEGRAM_MESSAGE_LENGTH = 4096


def split_message(text: str, max_len: int = MAX_TELEGRAM_MESSAGE_LENGTH) -> list[str]:
    """Split long text at paragraph boundaries."""
    if len(text) <= max_len:
        return [text]

    chunks: list[str] = []
    current = ""
    for paragraph in text.split("\n\n"):
        if len(current) + len(paragraph) + 2 > max_len:
            if current:
                chunks.append(current.strip())
                current = ""
            # If single paragraph exceeds max, split by lines
            if len(paragraph) > max_len:
                for line in paragraph.split("\n"):
                    if len(current) + len(line) + 1 > max_len:
                        if current:
                            chunks.append(current.strip())
                        current = line + "\n"
                    else:
                        current += line + "\n"
            else:
                current = paragraph + "\n\n"
        else:
            current += paragraph + "\n\n"

    if current.strip():
        chunks.append(current.strip())

    return chunks if chunks else [text[:max_len]]


class TelegramChannel(BaseChannel):
    """Telegram bot channel."""

    channel_type = ChannelType.TELEGRAM

    def __init__(self, settings: Settings, identity: IdentityResolver | None = None) -> None:
        self._settings = settings
        self._identity = identity
        self._bot: Bot | None = None
        self._dp: Dispatcher | None = None
        self._handler: MessageHandler | None = None
        self._stream_agent: Any = None
        self._polling_task: asyncio.Task[None] | None = None
        # approval_id -> future; the id rides in the card's callback data, so
        # each card answers its own prompt even when several are open.
        self._pending_approvals: dict[str, asyncio.Future[bool]] = {}
        self._own_username: str | None = None

    def set_stream_agent(self, agent: Any) -> None:
        """Set the Agent instance for streaming support."""
        self._stream_agent = agent

    async def request_approval(
        self,
        user_id: str,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        requested_by: str | None = None,
    ) -> ApprovalOutcome:
        """Send an inline-keyboard approval prompt and block until the user responds.

        *requested_by* names who asked when it wasn't the agent itself (an MCP client).
        """
        assert self._bot is not None

        args_preview = ", ".join(f"{k}={v}" for k, v in arguments.items())
        if len(args_preview) > 200:
            args_preview = args_preview[:200] + "…"

        approval_id = uuid.uuid4().hex[:16]
        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text="Approve", callback_data=f"tool_approve:{approval_id}"),
                    InlineKeyboardButton(text="Deny", callback_data=f"tool_deny:{approval_id}"),
                ]
            ]
        )

        origin = f"Requested by: {requested_by}\n" if requested_by else ""
        prompt_text = (
            f"*Approval required*\n\n{origin}Tool: `{tool_name}`\nArgs: `{args_preview}`\n\nAllow this action?"
        )
        chat_id = self._chat_id(user_id)
        # Registered before sending, so a tap that beats the send's return still counts.
        future: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        self._pending_approvals[approval_id] = future
        try:
            outcome = await self._send_approval_prompt(chat_id, prompt_text, keyboard, user_id, tool_name)
            if outcome is None:
                outcome = await await_decision(future, 120)
        finally:
            self._pending_approvals.pop(approval_id, None)
        if outcome is ApprovalOutcome.TIMED_OUT:
            logger.info("Approval timed out for user %s, tool %s", user_id, tool_name)
        return outcome

    async def _send_approval_prompt(
        self,
        chat_id: int,
        prompt_text: str,
        keyboard: InlineKeyboardMarkup,
        user_id: str,
        tool_name: str,
    ) -> ApprovalOutcome | None:
        """Send the approval card, retrying as plain text. UNAVAILABLE if neither send works, else None."""
        assert self._bot is not None
        try:
            await self._bot.send_message(
                chat_id=chat_id,
                text=markdown_to_telegram_html(prompt_text),
                reply_markup=keyboard,
            )
        except Exception as e:
            logger.warning("Approval markdown send failed, retrying plain: %s", e)
            try:
                await self._bot.send_message(
                    chat_id=chat_id,
                    text=prompt_text,
                    parse_mode=None,
                    reply_markup=keyboard,
                )
            except Exception as plain_err:
                logger.warning(
                    "Approval prompt undeliverable to %s for %s (%s); approval unavailable",
                    user_id,
                    tool_name,
                    plain_err,
                )
                return ApprovalOutcome.UNAVAILABLE
        return None

    # ── Sprint 11: in-call approval card (`user` mode) ──────────────

    _VOICE_APPROVAL_TEXT = {
        "de": ("📞 *Freigabe während des Anrufs*", "Erlauben?", "✅ Erlauben", "❌ Ablehnen"),
        "uk": ("📞 *Підтвердження під час дзвінка*", "Дозволити?", "✅ Дозволити", "❌ Відхилити"),
        "en": ("📞 *Approval needed during the call*", "Allow this action?", "✅ Allow", "❌ Deny"),
    }
    _VOICE_APPROVAL_FINAL = {
        "de": {
            "approved": "✅ Erlaubt",
            "denied": "❌ Abgelehnt",
            "expired": "⌛ Abgelaufen — nicht ausgeführt, wird im Nachgang geklärt",
            "call_ended": "📞 Anruf beendet — nicht ausgeführt",
        },
        "uk": {
            "approved": "✅ Дозволено",
            "denied": "❌ Відхилено",
            "expired": "⌛ Час вийшов — не виконано, з'ясуємо після дзвінка",
            "call_ended": "📞 Дзвінок завершено — не виконано",
        },
        "en": {
            "approved": "✅ Approved",
            "denied": "❌ Denied",
            "expired": "⌛ Expired — not executed, deferred to follow-up",
            "call_ended": "📞 Call ended — not executed",
        },
    }

    async def present_voice_approval(self, req: Any) -> bool:
        """Show the §6.5 approval card ([✅ Erlauben] [❌ Ablehnen]) to the
        initiating user. Returns True when the card was sent."""
        if self._bot is None:
            return False
        lang = str(getattr(req, "summary_spoken_language", "") or "en")[:2]
        title, question, allow, deny = self._VOICE_APPROVAL_TEXT.get(lang, self._VOICE_APPROVAL_TEXT["en"])
        keyboard = InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(text=allow, callback_data=f"vcall_ok:{req.approval_id}"),
                    InlineKeyboardButton(text=deny, callback_data=f"vcall_no:{req.approval_id}"),
                ]
            ]
        )
        text = f"{title}\n\n{req.summary}\n\n`{req.tool_name}`\n\n{question}"
        try:
            chat_id = self._chat_id(req.user_id)
        except ValueError:
            logger.warning("Voice approval: %r is not a Telegram chat id", req.user_id)
            return False
        try:
            message = await self._bot.send_message(
                chat_id=chat_id, text=markdown_to_telegram_html(text), reply_markup=keyboard
            )
        except Exception as e:
            logger.warning("Voice approval card send failed (%s), retrying plain", e)
            try:
                message = await self._bot.send_message(
                    chat_id=chat_id, text=text, parse_mode=None, reply_markup=keyboard
                )
            except Exception:
                logger.exception("Voice approval card could not be sent")
                return False
        req.extra["telegram_chat_id"] = chat_id
        req.extra["telegram_message_id"] = getattr(message, "message_id", None)
        return True

    async def finalize_voice_approval(self, req: Any, final_state: str) -> None:
        """Edit the card to its final state so no stale 'allow?' lingers."""
        if self._bot is None:
            return
        chat_id = req.extra.get("telegram_chat_id")
        message_id = req.extra.get("telegram_message_id")
        if chat_id is None or message_id is None:
            return
        lang = str(getattr(req, "summary_spoken_language", "") or "en")[:2]
        labels = self._VOICE_APPROVAL_FINAL.get(lang, self._VOICE_APPROVAL_FINAL["en"])
        label = labels.get(final_state, final_state)
        title, _q, _a, _d = self._VOICE_APPROVAL_TEXT.get(lang, self._VOICE_APPROVAL_TEXT["en"])
        text = f"{title}\n\n{req.summary}\n\n`{req.tool_name}`\n\n— {label}"
        with contextlib.suppress(Exception):
            await self._bot.edit_message_text(
                chat_id=chat_id, message_id=message_id, text=markdown_to_telegram_html(text), reply_markup=None
            )

    @property
    def name(self) -> str:
        return "telegram"

    async def resolve_internal_user_id(self, identifier: str) -> str:
        """Resolve a Telegram identifier to a numeric user ID.

        Handles three cases:
        - Already a numeric ID (e.g. "123456789") → returned as-is.
        - A @username → resolved to numeric ID via the Bot API.
        - A phone number → cannot be resolved via the Bot API (requires MTProto);
          returned unchanged so the caller can decide how to handle it.
        """
        clean = identifier.lstrip("+")
        if clean.isdigit():
            return clean

        """
        # This code does not work with:
        # Telegram server says - Bad Request: chat not found
        if self._bot is not None:
            try:
                identifier = f"@{identifier}"
                chat = await self._bot.get_chat(identifier)
                return str(chat.id)
            except Exception:
                logger.debug("Telegram: could not resolve identifier %r to user_id", identifier)
        """
        return identifier

    async def start(self, handler: MessageHandler) -> None:
        self._handler = handler
        token = self._settings.telegram_bot_token.get_secret_value()
        if not token:
            raise ValueError("PINCER_TELEGRAM_BOT_TOKEN is required")

        self._bot = Bot(
            token=token,
            default=DefaultBotProperties(parse_mode=ParseMode.HTML),
        )
        me = await self._bot.get_me()
        self._own_username = me.username

        self._dp = Dispatcher()

        router = Router()
        self._register_handlers(router)
        self._dp.include_router(router)

        logger.info("Starting Telegram polling...")
        self._polling_task = asyncio.create_task(self._dp.start_polling(self._bot, handle_signals=False))

    async def stop(self) -> None:
        # Polling runs in a background task; cancel it first so the dispatcher
        # stops. Only then call stop_polling() if needed (it may raise
        # "Polling is not started" if the task already exited).
        if self._polling_task:
            self._polling_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._polling_task
        if self._dp:
            try:
                await self._dp.stop_polling()
            except RuntimeError as e:
                if "Polling is not started" not in str(e):
                    raise
        if self._bot:
            await self._bot.session.close()
        logger.info("Telegram channel stopped")

    async def _typing(self, chat_id: int) -> None:
        """Send a typing indicator, ignoring failures.

        The indicator is cosmetic: a transient network blip talking to
        api.telegram.org must not abort handling of the user's message.
        """
        if self._bot is None:
            return
        try:
            await self._bot.send_chat_action(chat_id, ChatAction.TYPING)
        except TelegramAPIError as e:
            logger.debug("Typing indicator failed: %s", e)

    @staticmethod
    def _chat_id(user_id: str) -> int:
        """Parse `user_id` as a Telegram chat id, raising a clear single error if it isn't one.

        Callers must not catch a broad `Exception` around this and retry the
        same conversion — a non-numeric `user_id` (e.g. a canonical
        cross-channel identity string leaking in instead of the real Telegram
        id) will fail identically every time, so retrying just raises the same
        `ValueError` a second time, unhandled (issue #162).
        """
        try:
            return int(user_id)
        except ValueError as e:
            raise ValueError(
                f"TelegramChannel: invalid chat_id {user_id!r} (expected a numeric Telegram user/chat ID)"
            ) from e

    async def _answer(self, incoming: IncomingMessage) -> None:
        """Run the agent on a message and send its reply; a turn that raised is answered too."""
        assert self._handler is not None
        user_id = incoming.user_id
        try:
            response = await self._handler(incoming)
        except Exception:
            logger.exception("Agent error for Telegram user %s", user_id)
            response = TURN_FAILED_TEXT
        # "" when the message answered a question an agent tool is waiting on: that turn replies
        if response:
            await self.send(user_id, response)

    async def send(self, user_id: str, text: str, **kwargs: Any) -> None:
        assert self._bot is not None
        chat_id = self._chat_id(user_id)
        for chunk in split_message(text):
            try:
                await self._bot.send_message(
                    chat_id=chat_id,
                    text=markdown_to_telegram_html(chunk),
                )
            except Exception as e:
                logger.warning("Markdown send failed, retrying plain: %s", e)
                await self._bot.send_message(
                    chat_id=chat_id,
                    text=chunk,
                    parse_mode=None,
                )

    async def send_file(self, user_id: str, file_path: str, caption: str = "") -> None:
        """Send a file as a Telegram document."""
        assert self._bot is not None
        from aiogram.types import FSInputFile

        chat_id = self._chat_id(user_id)

        try:
            doc = FSInputFile(file_path)
            await self._bot.send_document(
                chat_id=chat_id,
                document=doc,
                caption=caption or None,
            )
        except Exception:
            logger.exception("Failed to send file %s", file_path)
            await self.send(user_id, f"Failed to send file: {file_path}")

    async def _download_image(self, url: str) -> bytes:
        """Download image bytes with a browser-like User-Agent."""
        import aiohttp

        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            ),
        }
        async with (
            aiohttp.ClientSession(headers=headers) as session,
            session.get(url, timeout=aiohttp.ClientTimeout(total=15)) as resp,
        ):
            if resp.status != 200:
                raise RuntimeError(f"HTTP {resp.status} fetching {url}")
            ct = resp.content_type or ""
            if not ct.startswith("image/") and "octet-stream" not in ct:
                raise RuntimeError(f"Not an image (content-type: {ct})")
            return await resp.read()

    async def send_photo(self, user_id: str, url: str, caption: str = "") -> None:
        """Send a photo from a URL inline in the chat.

        Tries three strategies in order:
        1. Pass the raw URL string to Telegram (works for publicly accessible images)
        2. Download with browser headers and send as BufferedInputFile
        Raises on failure so the caller can report the error to the LLM.
        """
        assert self._bot is not None
        from aiogram.types import BufferedInputFile

        chat_id = self._chat_id(user_id)

        # Fast path: let Telegram fetch the URL directly
        try:
            await self._bot.send_photo(chat_id=chat_id, photo=url, caption=caption or None)
            return
        except Exception:
            logger.debug("Telegram couldn't fetch URL directly, downloading ourselves: %s", url)

        # Slow path: download ourselves with browser headers
        data = await self._download_image(url)
        ext = url.rsplit(".", 1)[-1].lower() if "." in url else "jpg"
        if ext not in ("jpg", "jpeg", "png", "webp", "gif"):
            ext = "jpg"
        photo = BufferedInputFile(data, filename=f"image.{ext}")
        await self._bot.send_photo(chat_id=chat_id, photo=photo, caption=caption or None)

    async def send_photo_from_bytes(
        self,
        user_id: str,
        data: bytes,
        mimetype: str = "image/png",
        caption: str = "",
    ) -> None:
        """Send a photo supplied as raw bytes."""
        assert self._bot is not None
        from aiogram.types import BufferedInputFile

        ext = "png"
        if mimetype:
            sub = mimetype.split("/", 1)[-1].lower()
            if sub in ("jpeg", "jpg", "png", "webp", "gif"):
                ext = "jpg" if sub == "jpeg" else sub
        photo = BufferedInputFile(data, filename=f"image.{ext}")
        await self._bot.send_photo(chat_id=self._chat_id(user_id), photo=photo, caption=caption or None)

    async def send_animation(self, user_id: str, url: str, caption: str = "") -> None:
        """Send a GIF/animation from a URL inline in the chat.

        Same strategy as send_photo: try raw URL, then download + BufferedInputFile.
        Raises on failure so the caller can report the error to the LLM.
        """
        assert self._bot is not None
        from aiogram.types import BufferedInputFile

        chat_id = self._chat_id(user_id)

        try:
            await self._bot.send_animation(chat_id=chat_id, animation=url, caption=caption or None)
            return
        except Exception:
            logger.debug("Telegram couldn't fetch animation URL directly, downloading: %s", url)

        data = await self._download_image(url)
        animation = BufferedInputFile(data, filename="animation.gif")
        await self._bot.send_animation(chat_id=chat_id, animation=animation, caption=caption or None)

    async def send_streaming(self, user_id: str, chunks: AsyncIterator[str]) -> None:
        """Send a streaming response, editing the message as chunks arrive.

        When the response exceeds Telegram's 4096-char limit, the original
        message keeps the first portion and additional messages are sent for
        the remainder.
        """
        assert self._bot is not None
        chat_id = self._chat_id(user_id)

        msg = await self._bot.send_message(chat_id=chat_id, text="...", parse_mode=None)
        buffer = ""
        last_edit = time.monotonic()
        edit_interval = 1.5
        safe_limit = MAX_TELEGRAM_MESSAGE_LENGTH - 200

        async for chunk in chunks:
            buffer += chunk
            now = time.monotonic()
            if now - last_edit >= edit_interval and len(buffer) > 3:
                display = buffer[:safe_limit] if len(buffer) > safe_limit else buffer
                with contextlib.suppress(Exception):
                    await msg.edit_text(display, parse_mode=None)
                last_edit = now

        if not buffer:
            return

        parts = split_message(buffer)
        # First part: edit the original streaming message
        try:
            await msg.edit_text(markdown_to_telegram_html(parts[0]))
        except Exception:
            with contextlib.suppress(Exception):
                await msg.edit_text(parts[0], parse_mode=None)

        # Remaining parts: send as new messages so nothing is lost
        for part in parts[1:]:
            try:
                await self._bot.send_message(chat_id=chat_id, text=markdown_to_telegram_html(part))
            except Exception:
                with contextlib.suppress(Exception):
                    await self._bot.send_message(chat_id=chat_id, text=part, parse_mode=None)

    async def _is_guest_blocked(self, user_id: int) -> bool:
        if self._identity is None or self._settings.telegram_guests_allowed:
            return False
        return await self._identity.is_guest(ChannelType.TELEGRAM, user_id)

    @staticmethod
    def _is_group_chat(message: Message) -> bool:
        return message.chat.type in ("group", "supergroup")

    def _is_triggered_in_group(self, message: Message) -> bool:
        """True if a group message triggers Pincer; logs why when it doesn't.

        Mirrors the WhatsApp channel's group gating: one of the configured
        trigger words/phrases in the text/caption, a reply to one of the bot's
        own messages (on by default), or a mention of the bot's own @username
        (opt-in). A ``/command@username`` always triggers: with BotFather's
        privacy mode on (the default), it is the only way to address the bot
        before it has posted anything to reply to.
        """
        text = message.text or message.caption or ""
        if matches_group_trigger(text, self._settings.telegram_group_trigger):
            return True
        addressed = self._addressed_entities(message)
        if "bot_command" in addressed:
            return True
        # Log only once the message is skipped, so a reply that also carries a
        # mention doesn't log a misleading skip.
        skip_reason = "group message without trigger word, mention or reply"
        if self._replies_to_self(message):
            if self._settings.telegram_group_trigger_on_reply:
                return True
            skip_reason = "group reply ignored, PINCER_TELEGRAM_GROUP_TRIGGER_ON_REPLY is off"
        if "mention" in addressed:
            if self._settings.telegram_group_trigger_on_mention:
                return True
            skip_reason = "group @-mention ignored, PINCER_TELEGRAM_GROUP_TRIGGER_ON_MENTION is off"
        logger.debug("Telegram skip: %s", skip_reason)
        return False

    def _replies_to_self(self, message: Message) -> bool:
        return bool(
            message.reply_to_message
            and message.reply_to_message.from_user
            and self._bot
            and message.reply_to_message.from_user.id == self._bot.id
        )

    def _addressed_entities(self, message: Message) -> set[str]:
        """Entity types that address the bot: ``mention`` (@username), ``bot_command`` (/cmd@username)."""
        addressed: set[str] = set()
        if not self._own_username:
            return addressed
        text = message.text or message.caption or ""
        entities = message.entities or message.caption_entities or []
        own_mention = f"@{self._own_username.lower()}"
        # Entity offsets/lengths count UTF-16 code units, not code points,
        # so slice the UTF-16 encoding — a plain str slice drifts after any
        # emoji or other astral character earlier in the message.
        utf16 = text.encode("utf-16-le")
        for entity in entities:
            if entity.type not in ("mention", "bot_command"):
                continue
            start = entity.offset * 2
            span = utf16[start : start + entity.length * 2].decode("utf-16-le", errors="replace").lower()
            if (entity.type == "mention" and span == own_mention) or (
                entity.type == "bot_command" and span.endswith(own_mention)
            ):
                addressed.add(entity.type)
        return addressed

    def _register_handlers(self, router: Router) -> None:
        """Register all message handlers on the router."""

        @router.callback_query(F.data.startswith("tool_approve:") | F.data.startswith("tool_deny:"))
        async def handle_tool_approval(callback: CallbackQuery) -> None:
            data = callback.data or ""
            action, _, approval_id = data.partition(":")
            future = self._pending_approvals.get(approval_id)
            approved = action == "tool_approve"

            if future and not future.done():
                future.set_result(approved)
                label = "Approved" if approved else "Denied"
            else:
                # Expired, already answered, or a card from before a restart.
                label = "Expired"
            await callback.answer(label)
            if callback.message:
                with contextlib.suppress(Exception):
                    original = html.escape(callback.message.text or "")
                    await callback.message.edit_text(
                        f"{original}\n\n— <b>{html.escape(label)}</b>",
                    )

        @router.callback_query(F.data.startswith("vcall_ok:") | F.data.startswith("vcall_no:"))
        async def handle_voice_call_approval(callback: CallbackQuery) -> None:
            """Sprint 11: answer to an in-call approval card. The card is
            edited to its final state by the broker's finalizer."""
            from pincer.voice import approvals as voice_approvals

            data = callback.data or ""
            action, _, approval_id = data.partition(":")
            approved = action == "vcall_ok"
            by_user = str(callback.from_user.id) if callback.from_user else None
            accepted = voice_approvals.resolve(approval_id, approved, by_user_id=by_user)
            if accepted:
                await callback.answer("Approved" if approved else "Denied")
            else:
                await callback.answer("This request is no longer open.", show_alert=False)

        @router.message(CommandStart())
        async def cmd_start(message: Message) -> None:
            if not message.from_user:
                return
            if await self._is_guest_blocked(message.from_user.id):
                logger.debug("Telegram skip: %s not in identity map (guest)", message.from_user.id)
                return
            await message.answer(
                markdown_to_telegram_html(
                    f"*{self._settings.agent_name}* is ready!\n\n"
                    "I'm your personal AI agent. Send me a message, voice note, or photo.\n\n"
                    "Commands:\n"
                    "/clear — Reset conversation\n"
                    "/cost — Today's API spend\n"
                    "/help — Show this message"
                )
            )

        @router.message(Command("clear"))
        async def cmd_clear(message: Message) -> None:
            if not message.from_user:
                return
            if await self._is_guest_blocked(message.from_user.id):
                logger.debug("Telegram skip: %s not in identity map (guest)", message.from_user.id)
                return
            if self._handler:
                await self._handler(
                    IncomingMessage(
                        user_id=str(message.from_user.id),
                        channel="telegram",
                        text="/clear",
                        raw=message,
                    )
                )
            await message.answer("Conversation cleared.")

        @router.message(Command("cost"))
        async def cmd_cost(message: Message) -> None:
            if not message.from_user:
                return
            if await self._is_guest_blocked(message.from_user.id):
                logger.debug("Telegram skip: %s not in identity map (guest)", message.from_user.id)
                return
            if self._handler:
                response = await self._handler(
                    IncomingMessage(
                        user_id=str(message.from_user.id),
                        channel="telegram",
                        text="/cost",
                        raw=message,
                    )
                )
                await self.send(str(message.from_user.id), response)

        @router.message(Command("help"))
        async def cmd_help(message: Message) -> None:
            if not message.from_user:
                return
            if await self._is_guest_blocked(message.from_user.id):
                logger.debug("Telegram skip: %s not in identity map (guest)", message.from_user.id)
                return
            await message.answer(
                markdown_to_telegram_html(
                    "*Pincer Help*\n\n"
                    "Just send me a message and I'll help!\n\n"
                    "*I can:*\n"
                    "- Answer questions & chat\n"
                    "- Search the web\n"
                    "- Run shell commands (with approval)\n"
                    "- Read & write files\n"
                    "- Process voice notes & images\n\n"
                    "*Commands:*\n"
                    "/clear — Reset conversation\n"
                    "/cost — Today's API spend\n"
                    "/help — This message"
                )
            )

        @router.message(F.voice)
        async def handle_voice(message: Message) -> None:
            if not message.from_user:
                return
            if self._is_group_chat(message) and not self._is_triggered_in_group(message):
                return
            if await self._is_guest_blocked(message.from_user.id):
                logger.debug("Telegram skip: %s not in identity map (guest)", message.from_user.id)
                return
            assert self._bot is not None and self._handler is not None

            await self._typing(message.chat.id)

            voice = message.voice
            assert voice is not None
            file = await self._bot.get_file(voice.file_id)
            assert file.file_path is not None
            data = io.BytesIO()
            await self._bot.download_file(file.file_path, data)

            incoming = IncomingMessage(
                user_id=str(message.from_user.id),
                channel="telegram",
                text=message.caption or "",
                voice_data=data.getvalue(),
                voice_mime=voice.mime_type or "audio/ogg",
                raw=message,
                channel_type=ChannelType.TELEGRAM,
            )

            await self._answer(incoming)

        @router.message(F.photo)
        async def handle_photo(message: Message) -> None:
            if not message.from_user:
                return
            if self._is_group_chat(message) and not self._is_triggered_in_group(message):
                return
            if await self._is_guest_blocked(message.from_user.id):
                logger.debug("Telegram skip: %s not in identity map (guest)", message.from_user.id)
                return
            assert self._bot is not None and self._handler is not None

            await self._typing(message.chat.id)

            photo = message.photo[-1] if message.photo else None
            if not photo:
                return

            file = await self._bot.get_file(photo.file_id)
            assert file.file_path is not None
            data = io.BytesIO()
            await self._bot.download_file(file.file_path, data)

            incoming = IncomingMessage(
                user_id=str(message.from_user.id),
                channel="telegram",
                text=message.caption or "What's in this image?",
                images=[(data.getvalue(), "image/jpeg")],
                raw=message,
                channel_type=ChannelType.TELEGRAM,
            )

            await self._answer(incoming)

        @router.message(F.document)
        async def handle_document(message: Message) -> None:
            if not message.from_user:
                return
            if self._is_group_chat(message) and not self._is_triggered_in_group(message):
                return
            if await self._is_guest_blocked(message.from_user.id):
                logger.debug("Telegram skip: %s not in identity map (guest)", message.from_user.id)
                return
            assert self._bot is not None and self._handler is not None

            doc = message.document
            if not doc:
                return

            await self._typing(message.chat.id)

            file = await self._bot.get_file(doc.file_id)
            assert file.file_path is not None
            data = io.BytesIO()
            await self._bot.download_file(file.file_path, data)
            raw_bytes = data.getvalue()

            filename = doc.file_name or "unknown"
            mime = doc.mime_type or "application/octet-stream"

            image_mimes = {"image/jpeg", "image/png", "image/gif", "image/webp"}
            if mime in image_mimes:
                incoming = IncomingMessage(
                    user_id=str(message.from_user.id),
                    channel="telegram",
                    text=message.caption or "What's in this image?",
                    images=[(raw_bytes, mime)],
                    raw=message,
                    channel_type=ChannelType.TELEGRAM,
                )
            else:
                incoming = IncomingMessage(
                    user_id=str(message.from_user.id),
                    channel="telegram",
                    text=message.caption or "",
                    files=[(raw_bytes, mime, filename)],
                    raw=message,
                    channel_type=ChannelType.TELEGRAM,
                )

            await self._answer(incoming)

        @router.message(F.text)
        async def handle_text(message: Message) -> None:
            if not message.from_user:
                return
            if self._is_group_chat(message) and not self._is_triggered_in_group(message):
                return
            if await self._is_guest_blocked(message.from_user.id):
                logger.debug("Telegram skip: %s not in identity map (guest)", message.from_user.id)
                return
            if not message.text:
                return
            assert self._bot is not None and self._handler is not None

            await self._typing(message.chat.id)

            user_id = str(message.from_user.id)

            """
            # Use streaming if agent is available
            # TODO: streaming process should reviewed and reworked
            # main problem is telegram streaming bypass memory and
            # sessions management.
            if self._stream_agent is not None:
                from pincer.core.agent import StreamEventType

                async def text_chunks() -> AsyncIterator[str]:
                    async for chunk in self._stream_agent.handle_message_stream(
                        user_id=user_id,
                        channel="telegram",
                        text=message.text,
                    ):
                        if chunk.type == StreamEventType.TEXT:
                            yield chunk.content
                        elif chunk.type == StreamEventType.TOOL_START:
                            yield f"\n[{chunk.content}]\n"

                await self.send_streaming(user_id, text_chunks())
                return
            """

            incoming = IncomingMessage(
                user_id=user_id,
                channel="telegram",
                text=message.text,
                raw=message,
                channel_type=ChannelType.TELEGRAM,
            )

            await self._answer(incoming)
