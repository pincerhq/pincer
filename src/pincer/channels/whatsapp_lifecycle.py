"""When the WhatsApp channel is up: at startup, while an account is linked, and after it is unlinked.

`pincer run` must not wait for a QR scan, and an account linked later must work
without a restart. So the channel is put in the router only once WhatsApp is
connected, whenever that is, and taken out again when the phone removes the
device. `GET /api/settings/channels/whatsapp` reads the state through
`authorization()`, which also starts a pairing when one is needed.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from enum import StrEnum
from typing import TYPE_CHECKING

from pincer.channels.whatsapp import WhatsAppNotAuthorizedError, WhatsAppTimeoutError

if TYPE_CHECKING:
    from collections.abc import Callable

    from pincer.channels.base import BaseChannel, MessageHandler
    from pincer.channels.router import ChannelRouter
    from pincer.channels.whatsapp import PairingCode, WhatsAppChannel

logger = logging.getLogger(__name__)

NOT_AUTHORIZED = (
    "WhatsApp is enabled but not authorized, so it is offline. Link an account in the dashboard (Settings), "
    "with GET /api/settings/channels/whatsapp, or with `pincer whatsapp setup`."
)

#: How long the start waits for a linked account to connect; it goes on connecting in the background.
CONNECT_TIMEOUT = 30.0
#: How long a request waits for a QR code.
CODE_TIMEOUT = 15.0
_POLL_INTERVAL = 0.1
# How long a failure is worth reporting: whoever polls asks again within seconds,
# and a later visitor should get a new attempt instead.
_ERROR_TTL = 15.0


class WhatsAppUnavailableError(RuntimeError):
    """WhatsApp cannot be linked or connected right now; the message says why."""


class LinkState(StrEnum):
    """Where an account that is linked, or was just scanned, stands."""

    CONNECTING = "connecting"
    CONNECTED = "connected"


class WhatsAppLifecycle:
    """Runs one `WhatsAppChannel`, across several client sessions if need be."""

    def __init__(
        self,
        channel: WhatsAppChannel,
        router: ChannelRouter,
        channel_map: dict[str, BaseChannel],
        handler: MessageHandler,
        on_change: Callable[[], None] | None = None,
    ) -> None:
        self._channel = channel
        self._router = router
        self._channel_map = channel_map
        self._handler = handler
        self._on_change = on_change
        self._lock = asyncio.Lock()
        # True while WhatsApp is connected and registered.
        self._live = False
        # Follows a client that is not connected yet.
        self._session: asyncio.Task[None] | None = None
        # Whether that client logs in to a linked account, rather than pairing one.
        self._linked = False
        # Why the last client failed, and when, for the next request to report once.
        self._failure: tuple[str, float] | None = None
        channel.on_logged_out = self._logged_out

    async def start(self) -> bool:
        """Connect the linked account, if there is one; never waits for a QR scan. True if it is up.

        The caller rebuilds the identity map afterwards, once all channels are up.
        """
        async with self._lock:
            if await self._channel.is_paired() is False:
                logger.warning(NOT_AUTHORIZED)
                return False
            try:
                await self._channel.open(self._handler)
                await self._channel.wait_ready(CONNECT_TIMEOUT, stop_at_qr=True)
            except WhatsAppNotAuthorizedError:
                await self._channel.reset()
                logger.warning(NOT_AUTHORIZED)
                return False
            except WhatsAppTimeoutError:
                logger.warning("WhatsApp did not connect within %.0fs; it will come up once it does", CONNECT_TIMEOUT)
                self._follow_client(linked=True)
                return False
            except Exception as e:
                logger.warning("WhatsApp failed to start: %s", e)
                await self._channel.reset()
                return False
            self._go_live()
            return True

    async def settle(self, timeout: float) -> None:
        """Wait up to `timeout` seconds for a client that is still connecting to come up or fail."""
        if self._session is not None:
            await asyncio.wait({self._session}, timeout=timeout)

    async def authorization(self) -> LinkState | PairingCode:
        """The state of the linked account or, without one, a QR code that can still be scanned.

        Opens a client when none is running, to pair or to connect; concurrent callers share it.

        Raises:
            WhatsAppUnavailableError: WhatsApp refused the client or sent no QR code.
        """
        deadline = time.monotonic() + CODE_TIMEOUT
        while not self._live:
            self._raise_failure()
            await self._ensure_session()
            if self._live:
                break
            if self._linked or self._channel.scanned:
                return LinkState.CONNECTING
            code = self._channel.pairing_code
            if code is not None and code.ttl > 0:
                return code
            if time.monotonic() >= deadline:
                raise WhatsAppUnavailableError(f"WhatsApp sent no QR code within {CODE_TIMEOUT:.0f}s")
            await asyncio.sleep(_POLL_INTERVAL)
        return LinkState.CONNECTED

    def _raise_failure(self) -> None:
        """Report the last failure, once, if it is recent."""
        failure, self._failure = self._failure, None
        if failure is not None and time.monotonic() - failure[1] < _ERROR_TTL:
            raise WhatsAppUnavailableError(failure[0])

    async def _ensure_session(self) -> None:
        """Have a client running, unless the channel is up."""
        async with self._lock:
            if self._live or (self._session is not None and not self._session.done()):
                return
            # `pincer whatsapp setup` may have linked an account since the start.
            linked = await self._channel.is_paired() is True
            try:
                await self._channel.open(self._handler)
            except Exception as e:
                await self._channel.reset()
                raise WhatsAppUnavailableError(str(e)) from e
            self._follow_client(linked=linked)

    def _follow_client(self, *, linked: bool) -> None:
        self._linked = linked
        self._session = asyncio.create_task(self._follow(), name="whatsapp-session")

    async def _follow(self) -> None:
        """Wait for the open client: bring the channel up once it connects, drop the client if it can't."""
        channel = self._channel
        try:
            while True:
                # A linked account may take as long as it needs; a pairing ends with its last QR code.
                left = None if self._linked else max(0.0, channel.pairing_seconds_left())
                try:
                    await channel.wait_ready(left, stop_at_qr=self._linked)
                    break
                except WhatsAppNotAuthorizedError:
                    # No account after all (the store could not tell): this is a pairing.
                    self._linked = False
                except WhatsAppTimeoutError:
                    # A newer QR code, or the scan, may have moved the end of the pairing.
                    if channel.pairing_seconds_left() <= 0:
                        if channel.scanned:
                            raise
                        logger.info("WhatsApp pairing ended: no QR code was scanned")
                        await channel.reset()
                        return
        except Exception as e:
            logger.warning("WhatsApp failed to connect: %s", e)
            if not channel.logged_out:  # then the next request pairs again, which is the remedy
                self._failure = (str(e), time.monotonic())
            await channel.reset()
            return
        self._go_live()
        logger.info("WhatsApp connected; rebuilding the identity map")
        await self._router.rebuild_identity_map()

    def _go_live(self) -> None:
        self._live = True
        self._channel_map[self._channel.name] = self._channel
        self._router.register(self._channel.channel_type, self._channel)
        self._changed()

    def _changed(self) -> None:
        if self._on_change is not None:
            self._on_change()

    async def _logged_out(self) -> None:
        """The phone removed the device. Before the channel is up, whoever waits for it sees the failure."""
        async with self._lock:
            if not self._live:
                return
            self._live = False
            self._channel_map.pop(self._channel.name, None)
            self._router.unregister(self._channel.channel_type)
            self._changed()
            logger.warning(NOT_AUTHORIZED)
            await self._channel.reset()

    async def close(self) -> None:
        """Stop what is not in the router; the router's channels are stopped with the others."""
        if self._session is not None:
            self._session.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._session
        if not self._live:
            await self._channel.reset()
