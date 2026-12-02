"""The session key format: what builds a key and what takes it apart agree."""

from __future__ import annotations

import pytest

from pincer.db.session_keys import (
    canonical_conversation_id,
    channel_session_key,
    conversation_key,
    conversation_of,
    parse_conversation_key,
    rekeyed_session_id,
)

_CONVERSATION = "22222222-2222-4222-8222-222222222222"
_VISITOR = "11111111-1111-4111-8111-111111111111"
_UPPERCASE = "2222AAAA-2222-4222-8222-222222222222"


@pytest.mark.parametrize("user_id", ["alice", "teams:abc", _VISITOR])
@pytest.mark.parametrize("sent", [_CONVERSATION, _UPPERCASE])
def test_a_built_conversation_key_is_recognized_and_follows_a_rename(user_id, sent):
    conversation = canonical_conversation_id(sent)
    key = conversation_key(user_id, "web", conversation)

    assert parse_conversation_key(key) == (channel_session_key(user_id, "web"), conversation)
    assert conversation_of(key) == conversation
    assert rekeyed_session_id(key, user_id, "bob") == conversation_key("bob", "web", conversation)


@pytest.mark.parametrize("user_id", ["alice", "teams:abc"])
def test_a_built_channel_key_follows_a_rename_and_is_no_conversation(user_id):
    key = channel_session_key(user_id, "web")

    assert parse_conversation_key(key) is None
    assert rekeyed_session_id(key, user_id, "bob") == channel_session_key("bob", "web")


def test_a_conversation_id_has_one_spelling():
    assert canonical_conversation_id(_UPPERCASE) == _UPPERCASE.lower()
    with pytest.raises(ValueError, match="badly formed"):
        canonical_conversation_id("not-a-conversation")


@pytest.mark.parametrize(
    "key",
    [
        "web:alice",
        "web:alice:not-a-conversation",
        f"web:alice:{_UPPERCASE}",
        f"web:{_VISITOR}",  # a visitor's main session: their id is a UUID
        f"web::{_CONVERSATION}",
        f"telegram:alice:{_CONVERSATION}",
        _CONVERSATION,
        "",
    ],
)
def test_any_other_key_is_not_a_web_conversation(key):
    assert conversation_of(key) is None


@pytest.mark.parametrize(
    ("session_id", "moved"),
    [
        ("web:usr_ha", "web:bob"),
        (f"web:usr_ha:{_CONVERSATION}", f"web:bob:{_CONVERSATION}"),
        ("teams-chat-19:abc@thread.v2:usr_ha", "teams-chat-19:abc@thread.v2:bob"),
        ("web:usr_hash", None),
        (f"web:usr_hash:{_CONVERSATION}", None),
        (f"web:xusr_ha:{_CONVERSATION}", None),
        # The id appears as a whole segment, but not as the user's: the prefix holds it.
        (f"teams:usr_ha:usr_hash:{_CONVERSATION}", None),
        ("web:usr_ha:not-a-conversation", None),
        ("web:usr_ha:2222AAAA-2222-4222-8222-222222222222", None),  # not the canonical spelling
        ("voice:usr_ha", None),
        (f"voice:usr_ha:{_CONVERSATION}", None),
    ],
)
def test_a_rename_moves_a_key_only_where_the_id_is_its_user_segment(session_id, moved):
    assert rekeyed_session_id(session_id, "usr_ha", "bob") == moved
