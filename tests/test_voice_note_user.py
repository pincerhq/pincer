"""`pick_note_user`: whose memory a call's notes go to (#253, #451)."""

from __future__ import annotations

import pytest

from pincer.voice.note_user import (
    SOURCE_DEFAULT,
    SOURCE_GUEST,
    SOURCE_IDENTITY,
    SOURCE_INITIATOR,
    SOURCE_THREAD_OWNER,
    pick_note_user,
)

NUMBER = "+4930111"


@pytest.mark.parametrize(
    ("identity", "thread_owner", "initiator", "default_user", "outbound", "expected"),
    [
        # A registered user on another user's thread keeps the call (#451).
        ("bob", "alice", "777", "", True, ("bob", "bob", SOURCE_IDENTITY, False)),
        ("bob", "alice", "", "", False, ("bob", "bob", SOURCE_IDENTITY, False)),
        # No identity: the thread's owner, marked when an unknown number called in.
        ("", "alice", "website-demo", "", True, ("alice", "", SOURCE_THREAD_OWNER, False)),
        ("", "alice", "", "", False, ("alice", "", SOURCE_THREAD_OWNER, True)),
        # A synthetic owner is none.
        ("", "dashboard", "website-demo", "", True, ("website-demo", "", SOURCE_INITIATOR, False)),
        ("", "", "", "owner", True, ("owner", "", SOURCE_DEFAULT, False)),
        # An unknown caller never falls to the default user.
        ("", "", "", "owner", False, (NUMBER, "", SOURCE_GUEST, True)),
    ],
)
def test_pick_note_user(identity, thread_owner, initiator, default_user, outbound, expected):
    picked = pick_note_user(
        identity=identity,
        thread_owner=thread_owner,
        initiator=initiator,
        default_user=default_user,
        outbound=outbound,
        remote_number=NUMBER,
    )
    # `identity` is the only id that may claim an unowned thread.
    assert (picked.user_id, picked.identity, picked.source, picked.unverified_caller) == expected
