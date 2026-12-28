"""When the WhatsApp channel is up: at startup, while an account is linked, and after it is unlinked.

`pincer run` must not wait for a QR scan, and an account linked later must work
without a restart. So the channel is put in the router only once WhatsApp is
connected, whenever that is, and taken out again when the phone removes the
device or WhatsApp ends the login. `GET /api/settings/channels/whatsapp` reads the state through
`authorization()`, which also starts a pairing when one is needed.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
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
_ERROR_TTL = 30.0
# An account that appears in the store during a pairing was either just scanned here,
# which the client reports a moment later, or linked by `pincer whatsapp setup`, which
# needs a moment to finish: two clients on one session throw each other out.
_LINKED_ELSEWHERE_GRACE = 5.0


class WhatsAppUnavailableError(RuntimeError):
    """WhatsApp cannot be linked or connected right now; the message says why."""


class LinkState(StrEnum):
    """Where an account that is linked, or was just scanned, stands."""

    CONNECTING = "connecting"
    CONNECTED = "connected"


@dataclass(frozen=True)
class _Failure:
    """Why WhatsApp could not be linked or connected, and when (`time.monotonic()`)."""

    reason: str
    at: float = field(default_factory=time.monotonic)


@dataclass(eq=False)
class _Session:
    """A client that is not connected yet, and the requests' view of it."""

    # Whether it logs in to a linked account, rather than pairing one.
    linked: bool
    task: asyncio.Task[None] | None = None
    # Stays here for every request that waited for this client.
    failure: _Failure | None = None

    @property
    def running(self) -> bool:
        return self.task is not None and not self.task.done()

    async def cancel(self) -> None:
        if self.task is not None and self.running:
            self.task.cancel()
            await asyncio.wait({self.task})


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
        self._session: _Session | None = None
        # Why the last client failed, for the next request to report once.
        self._failure: _Failure | None = None
        channel.on_login_failure = self._login_failed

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
        if self._session is not None and self._session.task is not None:
            await asyncio.wait({self._session.task}, timeout=timeout)

    async def authorization(self) -> LinkState | PairingCode:
        """The state of the linked account or, without one, a QR code that can still be scanned.

        Opens a client when none is running, to pair or to connect; concurrent callers share it.

        Raises:
            WhatsAppUnavailableError: WhatsApp refused the client or sent no QR code.
        """
        deadline = time.monotonic() + CODE_TIMEOUT
        session: _Session | None = None
        while not self._live:
            self._raise_failure(session)
            session = await self._ensure_session(joined=session)
            if self._live or session is None:
                continue
            if session.linked or self._channel.scanned:
                return LinkState.CONNECTING
            code = self._channel.pairing_code
            if code is not None and code.ttl > 0:
                return code
            if time.monotonic() >= deadline:
                raise WhatsAppUnavailableError(f"WhatsApp sent no QR code within {CODE_TIMEOUT:.0f}s")
            await asyncio.sleep(_POLL_INTERVAL)
        return LinkState.CONNECTED

    def _raise_failure(self, joined: _Session | None) -> None:
        """Report why the client this request waited for failed or, once and if it is recent, the last one."""
        failure = joined.failure if joined is not None else None
        if failure is None:
            failure, self._failure = self._failure, None
            if failure is None or time.monotonic() - failure.at >= _ERROR_TTL:
                return
        elif failure is self._failure:
            self._failure = None
        raise WhatsAppUnavailableError(failure.reason)

    async def _ensure_session(self, *, joined: _Session | None) -> _Session | None:
        """The running client's session, started if there is none; None if the channel is up.

        `joined` is the session the request already waits for, if any.
        """
        async with self._lock:
            if self._live:
                return None
            session = self._session
            if session is not None and session.running:
                # The store is read once per request, not on every turn of its wait.
                if session is joined or not await self._linked_elsewhere(session):
                    return session
                logger.info("WhatsApp: an account was linked meanwhile; ending the pairing to connect it")
                await session.cancel()
                await self._channel.reset()
            # `pincer whatsapp setup` may have linked an account since the start.
            linked = await self._channel.is_paired() is True
            try:
                await self._channel.open(self._handler)
            except Exception as e:
                await self._channel.reset()
                raise WhatsAppUnavailableError(str(e)) from e
            return self._follow_client(linked=linked)

    async def _linked_elsewhere(self, session: _Session) -> bool:
        """Whether another process linked an account while this session offers QR codes."""
        if session.linked or self._channel.scanned or await self._channel.is_paired() is not True:
            return False
        await asyncio.sleep(_LINKED_ELSEWHERE_GRACE)
        # Otherwise it was this pairing's own scan, or the session has ended and says why.
        return session.running and not self._channel.scanned

    def _follow_client(self, *, linked: bool) -> _Session:
        session = self._session = _Session(linked)
        session.task = asyncio.create_task(self._follow(session), name="whatsapp-session")
        return session

    async def _follow(self, session: _Session) -> None:
        """Wait for the open client: bring the channel up once it connects, drop the client if it can't."""
        channel = self._channel
        try:
            while True:
                # A linked account may take as long as it needs; a pairing ends with its last QR code.
                left = None if session.linked else max(0.0, channel.pairing_seconds_left())
                try:
                    await channel.wait_ready(left, stop_at_qr=session.linked)
                    break
                except WhatsAppNotAuthorizedError:
                    # No account after all (the store could not tell): this is a pairing.
                    session.linked = False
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
                session.failure = self._failure = _Failure(str(e))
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

    async def _login_failed(self) -> None:
        """WhatsApp ended the login for good: the phone removed the device, or WhatsApp refuses the client.

        Before the channel is up, whoever waits for the client sees the failure.
        """
        async with self._lock:
            error = self._channel.login_error
            if not self._live or error is None:  # None: that client is gone, and another is up
                return
            self._live = False
            self._channel_map.pop(self._channel.name, None)
            self._router.unregister(self._channel.channel_type)
            self._changed()
            if self._channel.logged_out:
                logger.warning(NOT_AUTHORIZED)
            else:
                logger.warning("WhatsApp is offline: %s", error)
                self._failure = _Failure(f"WhatsApp login failed: {error}")
            await self._channel.reset()

    async def close(self) -> None:
        """Stop what is not in the router; the router's channels are stopped with the others."""
        if self._session is not None:
            await self._session.cancel()
        if not self._live:
            await self._channel.reset()
