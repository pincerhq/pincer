"""Abstract channel interface."""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, NamedTuple

logger = logging.getLogger(__name__)


class ChannelType(StrEnum):
    """Supported communication channels."""

    TELEGRAM = "telegram"
    WHATSAPP = "whatsapp"
    DISCORD = "discord"
    CLI = "cli"
    WEB = "web"
    VOICE = "voice"
    SIGNAL = "signal"
    SLACK = "slack"
    TEAMS = "teams"


@dataclass
class IncomingMessage:
    """Unified incoming message from any channel."""

    user_id: str
    channel: str
    text: str = ""
    images: list[tuple[bytes, str]] = field(default_factory=list)  # (raw_bytes, media_type)
    files: list[tuple[bytes, str, str]] = field(default_factory=list)  # (raw_bytes, mime, filename)
    voice_data: bytes | None = None
    voice_mime: str = ""
    reply_to_message_id: str | None = None
    raw: Any = None

    # Cross-channel identity — populated by IdentityMiddleware, not by adapters.
    pincer_user_id: str = ""
    channel_type: ChannelType = ChannelType.TELEGRAM
    # Alternative raw IDs for the same sender (e.g. WhatsApp LID + phone number).
    # IdentityMiddleware tries these in order after user_id.
    alt_user_ids: list[str] = field(default_factory=list)

    # Adapter override for the session key when the channel name and the
    # conversation-isolation key differ (e.g. Teams: channel="teams",
    # session_id="teams-thread-{root}"). When set, session management uses
    # session_id; channel is used only for identity and memory tagging.
    session_id: str | None = None

    # Exact session key, independent of the resolved identity. Voice sets one
    # per call so the streaming turn and the blocking path (guard
    # regeneration) share one history that no other call can touch.
    session_key: str | None = None

    # Channel-supplied system-prompt addition for this turn (appended to the
    # agent's system prompt). Voice uses it for the live-call rules, the
    # language policy, and the current phase instruction — all in the call
    # language pinned in CallState.language.
    extra_system: str | None = None

    # Sprint 3: generic media fields (used by WhatsApp)
    media_type: str | None = None  # "image", "audio", "document", None
    media_data: bytes | None = None
    media_mimetype: str | None = None
    media_filename: str | None = None
    is_voice_note: bool = False

    @property
    def has_voice(self) -> bool:
        return self.voice_data is not None

    @property
    def has_files(self) -> bool:
        return len(self.files) > 0


# Type for the callback the channel calls when a message arrives
MessageHandler = Callable[[IncomingMessage], Awaitable[str]]

# What the user gets when the handler raised: a failed turn is never silent (issue #345)
TURN_FAILED_TEXT = "⚠️ Something went wrong. Please try again."


class TurnAnswer(NamedTuple):
    """What a channel sends for a message. No text when the message answered a question an agent tool is
    waiting on: that turn replies."""

    text: str
    failed: bool = False


class BaseChannel(ABC):
    """Abstract messaging channel."""

    channel_type: ChannelType = ChannelType.TELEGRAM

    @property
    @abstractmethod
    def name(self) -> str:
        """Channel identifier (e.g. 'telegram', 'whatsapp')."""
        ...

    @abstractmethod
    async def start(self, handler: MessageHandler) -> None:
        """Start listening for messages."""
        ...

    @abstractmethod
    async def stop(self) -> None:
        """Disconnect and clean up."""
        ...

    @abstractmethod
    async def send(self, user_id: str, text: str, **kwargs: Any) -> None:
        """Send a message to a user."""
        ...

    async def _run_turn(self, handler: MessageHandler, incoming: IncomingMessage) -> TurnAnswer:
        """Run the agent on a message. A turn that raised is logged and answered too: every channel gets its
        reply here, so that none stays silent."""
        try:
            return TurnAnswer(await handler(incoming))
        except Exception:
            logger.exception("Agent error for %s user %s", self.name, incoming.user_id)
            return TurnAnswer(TURN_FAILED_TEXT, failed=True)

    async def send_file(self, user_id: str, file_path: str, caption: str = "") -> None:
        """Send a file to a user. Default implementation sends a text link."""
        await self.send(user_id, f"[File: {file_path}] {caption}".strip())

    async def send_photo(self, user_id: str, url: str, caption: str = "") -> None:
        """Send a photo from a URL. Default implementation sends a text link."""
        await self.send(user_id, f"{caption}\n{url}".strip())

    async def send_photo_from_bytes(
        self,
        user_id: str,
        data: bytes,
        mimetype: str = "image/png",
        caption: str = "",
    ) -> None:
        """Send a photo from raw bytes. Default implementation sends the caption as text."""
        await self.send(user_id, caption or "[image]")

    async def send_animation(self, user_id: str, url: str, caption: str = "") -> None:
        """Send an animation/GIF from a URL. Default implementation sends a text link."""
        await self.send(user_id, f"{caption}\n{url}".strip())

    async def send_streaming(self, user_id: str, chunks: AsyncIterator[str]) -> None:
        """Send a streaming response by progressively updating the message.
        Default implementation collects all chunks and sends as one message."""
        full = ""
        async for chunk in chunks:
            full += chunk
        if full:
            await self.send(user_id, full)

    async def resolve_internal_user_id(self, identifier: str) -> str:
        """Resolve a human-readable identifier to the channel's internal user ID.

        Called by the identity layer to translate config-provided values (e.g. a
        phone number or email) to the real ID the service uses at runtime (e.g. a
        WhatsApp LID or a Telegram numeric user ID).

        Returns the internal ID string on success, or the original identifier
        if the channel does not support this resolution or cannot translate it
        yet (e.g. because the session hasn't received the necessary data).
        Raises when the lookup itself fails; the identity layer then leaves
        the pair out of the identity map rather than storing a guess.

        Override in channel subclasses that can perform the translation.
        """
        return identifier
