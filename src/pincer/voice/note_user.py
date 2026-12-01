"""Whose memory a call's notes go to (issue #253).

One answer for every note of a call: the in-call ``memory_note``, the
post-call outcome and follow-up notes, and the thread's own note. The order:

1. The owner of the call's thread: a matter is one user's, whoever is on the
   line (an unknown number calling back on it included).
2. The call's own Pincer identity: the user who placed it, else a registered
   caller (inbound) or a registered callee (outbound, nobody recorded as
   placing it: a reminder call to the user's own phone).
3. Outbound only: the initiator as tracked without an identity (a synthetic
   initiator such as the website demo keeps its notes to itself, the pre-#252
   key), then ``PINCER_DEFAULT_USER_ID``.
4. The remote party's guest id, ``voice:<number>``: the channel middleware's
   name for an unknown voice sender.

An unknown inbound caller never falls to the default user: a stranger's call
does not write into the owner's memory unless it is on the owner's thread.
Steps 3 (the default user) and 4 are logged.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from pincer.voice.tool_policy import META_REMOTE_USER, is_owner_identity

if TYPE_CHECKING:
    from pincer.voice.engine import CallState

logger = logging.getLogger(__name__)

GUEST_USER_PREFIX = "voice:"

SOURCE_THREAD_OWNER = "thread_owner"
SOURCE_IDENTITY = "identity"
SOURCE_INITIATOR = "initiator"
SOURCE_DEFAULT = "default"
SOURCE_GUEST = "guest"


@dataclass(frozen=True)
class NoteUser:
    """The user a call's notes are stored under, and why."""

    user_id: str
    # The call's own Pincer identity ("" when none): the only id that may
    # claim an unowned thread. Never a guest or synthetic id.
    identity: str = ""
    source: str = SOURCE_GUEST


def real_identity(user_id: object) -> str:
    """The id when it is a real Pincer identity, else "" (synthetic initiators
    and empty values are none)."""
    value = str(user_id or "").strip()
    return value if is_owner_identity(value) else ""


def guest_user_id(number: str) -> str:
    """The guest id of a phone number no identity is registered on."""
    cleaned = str(number or "").strip()
    return f"{GUEST_USER_PREFIX}{cleaned or 'unknown'}"


def pick_note_user(
    *,
    thread_owner: str = "",
    identity: str = "",
    initiator: str = "",
    default_user: str = "",
    outbound: bool = True,
    remote_number: str = "",
) -> NoteUser:
    """The order in the module docstring, without any lookups."""
    identity = real_identity(identity)
    if owner := real_identity(thread_owner):
        return NoteUser(owner, identity, SOURCE_THREAD_OWNER)
    if identity:
        return NoteUser(identity, identity, SOURCE_IDENTITY)
    if outbound:
        if initiator := str(initiator or "").strip():
            return NoteUser(initiator, "", SOURCE_INITIATOR)
        if default := str(default_user or "").strip():
            return NoteUser(default, "", SOURCE_DEFAULT)
    return NoteUser(guest_user_id(remote_number), "", SOURCE_GUEST)


def log_fallback(note_user: NoteUser, ref: str) -> None:
    """Say so when no identity was known for a call's (or thread's) notes."""
    if note_user.source == SOURCE_DEFAULT:
        logger.info("No identity for %s: notes stored under the default user", ref)
    elif note_user.source == SOURCE_GUEST:
        from pincer.voice.pii_guard import mask_phone_number

        number = note_user.user_id.removeprefix(GUEST_USER_PREFIX)
        logger.info("No identity for %s: notes stored as guest %s%s", ref, GUEST_USER_PREFIX, mask_phone_number(number))


def _live_state(call_sid: str) -> CallState | None:
    try:
        from pincer.voice.twiml_server import get_engine

        engine = get_engine()
        return engine.get_call_state(call_sid) if engine is not None else None
    except Exception:
        logger.debug("Live call state unavailable [%s]", call_sid, exc_info=True)
        return None


async def _thread_owner(call_sid: str, settings: Any) -> str:
    try:
        from pincer.voice.threads import get_thread_manager

        return await get_thread_manager(settings).owner_for_call(call_sid)
    except Exception:
        logger.debug("Thread owner lookup failed [%s]", call_sid, exc_info=True)
        return ""


async def note_user_for_call(call_sid: str, settings: Any, state: CallState | None = None) -> NoteUser:
    """Resolve, and log a fallback, for a live or just-ended call.

    ``state`` is the call's state when the caller has it (the post-call
    pipeline); an in-call tool passes None and the engine's live state is used.
    """
    from pincer.voice import status_notify
    from pincer.voice.engine import CallDirection

    if state is None:
        state = _live_state(call_sid)
    info = status_notify.owner_info_for_call(call_sid)
    outbound = info is not None or (state is not None and state.direction == CallDirection.OUTBOUND)

    identity = status_notify.owner_id_for_call(call_sid)
    if not identity and state is not None:
        if not outbound:
            identity = real_identity(state.pincer_user_id)
        elif info is None:
            # Nobody is recorded as placing it: a registered callee (the user's
            # own phone) is the call's user. With an initiator recorded (the
            # website demo, say), the callee's identity never is: a call
            # placed by someone else must not write into their memory.
            metadata = state.metadata if isinstance(state.metadata, dict) else {}
            identity = real_identity(metadata.get(META_REMOTE_USER))

    if state is not None:
        remote = (state.target_number or state.caller_number) if outbound else state.caller_number
    else:
        remote = info.target_number if info is not None else ""

    note_user = pick_note_user(
        thread_owner=await _thread_owner(call_sid, settings),
        identity=identity,
        initiator=info.user_id if info is not None else "",
        default_user=str(getattr(settings, "default_user_id", "") or ""),
        outbound=outbound,
        remote_number=remote,
    )
    log_fallback(note_user, f"call {call_sid}")
    return note_user
