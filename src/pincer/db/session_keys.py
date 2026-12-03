"""The format of session keys: the one place that builds them and takes them apart.

A key is `<prefix>:<user_id>`, where the prefix is a channel, a Slack or Teams
conversation, or `unified`. A web chat conversation is nested under its user's
channel session: `web:<user_id>:<conversation uuid>`. A call's key is
`voice:<call>`. Prefixes and user ids can contain colons themselves
(`teams-chat-19:abc@thread.v2`, `teams:{aad_id}`), so a key alone does not say
where one ends and the other begins.
"""

from __future__ import annotations

import uuid

_CALL_PREFIX = "voice:"


def channel_session_key(user_id: str, channel: str) -> str:
    """A user's main session on a channel (no conversation, no identity)."""
    return f"{channel}:{user_id}"


def conversation_key(user_id: str, channel: str, conversation_id: str) -> str:
    """One conversation of a user's, nested under their channel session.

    `conversation_id` must be canonical (`canonical_conversation_id`), or
    `parse_conversation_key` does not recognize the key.
    """
    return f"{channel_session_key(user_id, channel)}:{conversation_id}"


def call_session_key(call_sid: str) -> str:
    """A phone call's own session: it belongs to the call, not to a user."""
    return f"{_CALL_PREFIX}{call_sid}"


def canonical_conversation_id(value: str) -> str:
    """The one spelling of a conversation id, a lowercase UUID, so a change of case is not a second session.

    Raises:
        ValueError: `value` is not a UUID.
    """
    return str(uuid.UUID(value))


def parse_conversation_key(key: str) -> tuple[str, str] | None:
    """The (channel session key, conversation id) `conversation_key` joined.

    None unless the key is `<channel>:<user>:<canonical uuid>`, so a main
    session whose user id is a UUID (`web:<uuid>`) is not a conversation. One
    whose user id or prefix has a colon before a UUID (`web:teams:<uuid>`)
    reads the same as a conversation of `teams`, and is taken for one.
    """
    head, _, conversation = key.rpartition(":")
    channel, _, user_id = head.partition(":")
    if not channel or not user_id:
        return None
    try:
        if canonical_conversation_id(conversation) != conversation:
            return None
    except ValueError:
        return None
    return head, conversation


def conversation_of(key: str) -> str | None:
    """The web chat conversation a `web:<user>:<conversation>` key is, or None for any other key."""
    parsed = parse_conversation_key(key)
    if parsed is None:
        return None
    head, conversation = parsed
    return conversation if head.startswith("web:") else None


def rekeyed_session_id(session_id: str, old_user_id: str, new_user_id: str) -> str | None:
    """The key a session moves to when its user is renamed, or None if it stays.

    The id must be a whole segment, exactly the old id, at the end of the key
    or of the channel session a conversation is nested under; a key that only
    contains it does not move. `voice:` keys belong to a call, not a user, and
    never do.
    """
    if session_id.startswith(_CALL_PREFIX):
        return None
    suffix = f":{old_user_id}"
    if session_id.endswith(suffix):
        return f"{session_id.removesuffix(suffix)}:{new_user_id}"
    parsed = parse_conversation_key(session_id)
    if parsed is None or not parsed[0].endswith(suffix):
        return None
    head, conversation = parsed
    return f"{head.removesuffix(suffix)}:{new_user_id}:{conversation}"
