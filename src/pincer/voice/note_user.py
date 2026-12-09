"""Whose memory a call's notes go to (issues #253, #451).

One answer for the call's own notes: the in-call ``memory_note``, and the
post-call outcome and follow-up notes. The order:

1. The call's own Pincer identity: the user who placed it, else a registered
   caller (inbound) or a registered callee (outbound, nobody recorded as
   placing it: a reminder call to the user's own phone). A registered user
   calling on another user's thread keeps the call in their own memory (#451).
2. The owner of the call's thread, for a call with no identity: an unknown
   number calling back on the owner's matter, or a synthetic initiator (the
   website demo) placing a call on an owned thread.
3. Outbound only: the initiator as tracked without an identity (a synthetic
   initiator such as the website demo keeps its notes to itself, the pre-#252
   key), then ``PINCER_DEFAULT_USER_ID``.
4. The remote party's raw number: the id a streamed voice turn searches and
   stores memory under (`PhoneCallChannel`'s ``canonical_id``), so a repeat
   caller's next call recalls these notes.

The thread's own note (``thread:{id}``) is not decided here: it always goes to
the thread's owner (`ThreadManager._thread_note_user`), and only on an unowned
thread does it follow this order.

An unknown inbound caller never falls to the default user: a stranger's call
does not write into the owner's memory unless it is on the owner's thread.
Steps 3 (the default user) and 4 are logged where a note is stored
(`log_fallback`), not here: most calls nobody answers store none.

Step 2 rests on the caller ID for an inbound call, and a caller ID can be
spoofed. Notes of an inbound call with no identity are marked
(`NoteUser.unverified_caller`), in the text too: recall shows only the text.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from pincer.voice.tool_policy import META_REMOTE_USER, is_owner_identity

if TYPE_CHECKING:
    from pincer.voice.engine import CallState

logger = logging.getLogger(__name__)

GUEST_UNKNOWN = "voice:unknown"
# The thread note's user before #253 when no default user was set: nobody's.
LEGACY_GUEST = "voice"

UNVERIFIED_TAG = "unverified_caller"
UNVERIFIED_LABEL = ", unverified caller"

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
    # An inbound call from a number no identity is registered on: what the
    # caller said may be stored in the thread owner's memory.
    unverified_caller: bool = False

    @property
    def label_suffix(self) -> str:
        """Goes into a note's bracketed label, which recall shows the model."""
        return UNVERIFIED_LABEL if self.unverified_caller else ""

    @property
    def tags(self) -> list[str]:
        return [UNVERIFIED_TAG] if self.unverified_caller else []


def real_identity(user_id: object) -> str:
    """The id when it is a real Pincer identity, else "" (synthetic initiators
    and empty values are none)."""
    value = str(user_id or "").strip()
    return value if is_owner_identity(value) else ""


def guest_user_id(number: str) -> str:
    """The memory key of a phone number no identity is registered on."""
    return str(number or "").strip() or GUEST_UNKNOWN


def is_person(user_id: object) -> bool:
    """A real identity, not a guest key (a raw number, or no number at all)."""
    value = real_identity(user_id)
    return bool(value) and value not in (GUEST_UNKNOWN, LEGACY_GUEST) and not value.startswith("+")


def pick_note_user(
    *,
    identity: str = "",
    thread_owner: str = "",
    initiator: str = "",
    default_user: str = "",
    outbound: bool = True,
    remote_number: str = "",
) -> NoteUser:
    """The order in the module docstring, without any lookups."""
    identity = real_identity(identity)
    unverified = not outbound and not identity
    if identity:
        return NoteUser(identity, identity, SOURCE_IDENTITY)
    if owner := real_identity(thread_owner):
        return NoteUser(owner, "", SOURCE_THREAD_OWNER, unverified)
    if outbound:
        if initiator := str(initiator or "").strip():
            return NoteUser(initiator, "", SOURCE_INITIATOR)
        if default := str(default_user or "").strip():
            return NoteUser(default, "", SOURCE_DEFAULT)
    return NoteUser(guest_user_id(remote_number), "", SOURCE_GUEST, unverified)


def log_fallback(note_user: NoteUser, ref: str) -> None:
    """Say so when no identity was known for a call's (or thread's) notes."""
    if note_user.source == SOURCE_DEFAULT:
        logger.info("No identity for %s: notes stored under the default user", ref)
    elif note_user.source == SOURCE_GUEST:
        from pincer.voice.pii_guard import mask_phone_number

        guest = note_user.user_id
        shown = guest if guest == GUEST_UNKNOWN else mask_phone_number(guest)
        logger.info("No identity for %s: notes stored as guest %s", ref, shown)


def _live_state(call_sid: str) -> CallState | None:
    try:
        from pincer.voice.twiml_server import get_engine

        engine = get_engine()
        return engine.get_call_state(call_sid) if engine is not None else None
    except Exception:
        logger.warning("Live call state unavailable [%s]: its notes may go to a guest", call_sid, exc_info=True)
        return None


async def _thread_owner(call_sid: str, settings: Any) -> str:
    try:
        from pincer.voice.threads import get_thread_manager

        return await get_thread_manager(settings).owner_for_call(call_sid)
    except Exception:
        logger.warning("Thread owner lookup failed [%s]: notes may miss the owner", call_sid, exc_info=True)
        return ""


async def note_user_for_call(call_sid: str, settings: Any, state: CallState | None = None) -> NoteUser:
    """Resolve for a live or just-ended call.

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

    return pick_note_user(
        identity=identity,
        thread_owner=await _thread_owner(call_sid, settings),
        initiator=info.user_id if info is not None else "",
        default_user=str(getattr(settings, "default_user_id", "") or ""),
        outbound=outbound,
        remote_number=remote,
    )
