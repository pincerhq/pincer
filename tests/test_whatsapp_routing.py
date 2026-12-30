"""Tests for WhatsApp message routing (self-chat vs outgoing vs allowlist vs groups)."""

import asyncio
import sys
import time
from types import ModuleType
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest

from pincer.channels.base import TURN_FAILED_TEXT, ChannelType, IncomingMessage
from pincer.core.approval import ApprovalOutcome


def _ensure_neonize_mocks():
    """Pre-populate sys.modules with neonize stubs so whatsapp.py can import."""
    for name in (
        "neonize",
        "neonize.aioze",
        "neonize.aioze.client",
        "neonize.aioze.events",
        "neonize.proto",
        "neonize.proto.waE2E",
        "neonize.proto.waE2E.WAWebProtobufsE2E_pb2",
        "neonize.utils",
        "neonize.utils.enum",
        "neonize.client",
        "magic",
    ):
        if name not in sys.modules:
            sys.modules[name] = ModuleType(name)

    neonize_client = sys.modules["neonize.aioze.client"]
    neonize_client.NewAClient = MagicMock  # type: ignore[attr-defined]

    neonize_events = sys.modules["neonize.aioze.events"]
    for ev in (
        "ConnectedEv",
        "MessageEv",
        "PairStatusEv",
        "QREv",
        "ConnectFailureEv",
        "ClientOutdatedEv",
        "LoggedOutEv",
        "StreamErrorEv",
        "StreamReplacedEv",
        "TemporaryBanEv",
    ):
        setattr(neonize_events, ev, type(ev, (), {}))
    mock_loop = MagicMock()
    mock_loop.is_running.return_value = False
    neonize_events.event_global_loop = mock_loop  # type: ignore[attr-defined]

    neonize_proto = sys.modules["neonize.proto.waE2E.WAWebProtobufsE2E_pb2"]
    neonize_proto.Message = MagicMock  # type: ignore[attr-defined]

    neonize_utils = sys.modules["neonize.utils"]
    neonize_utils.build_jid = MagicMock()  # type: ignore[attr-defined]
    neonize_utils.Jid2String = MagicMock(return_value="1234@s.whatsapp.net")  # type: ignore[attr-defined]
    neonize_utils.log = MagicMock()  # type: ignore[attr-defined]

    neonize_enum = sys.modules["neonize.utils.enum"]
    neonize_enum.ChatPresence = MagicMock()  # type: ignore[attr-defined]
    neonize_enum.ChatPresenceMedia = MagicMock()  # type: ignore[attr-defined]


_ensure_neonize_mocks()

if "pincer.channels.whatsapp" in sys.modules:
    del sys.modules["pincer.channels.whatsapp"]

from pincer.channels.whatsapp import WhatsAppChannel, _active_group  # noqa: E402

OWNER_PHONE = "491622549781"
OTHER_PHONE = "4917612345678"
TOM_LID = "207855026221128"


def _make_settings(
    whatsapp_self_chat_only: bool = True,
    whatsapp_group_trigger: str = "pincer",
    whatsapp_group_trigger_on_mention: bool = False,
    whatsapp_group_trigger_on_reply: bool = True,
):
    settings = MagicMock()
    settings.whatsapp_self_chat_only = whatsapp_self_chat_only
    settings.whatsapp_group_trigger = whatsapp_group_trigger
    settings.whatsapp_group_trigger_on_mention = whatsapp_group_trigger_on_mention
    settings.whatsapp_group_trigger_on_reply = whatsapp_group_trigger_on_reply
    settings.data_dir = "/tmp/test"
    settings.openai_api_key.get_secret_value.return_value = "test-key"
    return settings


def _make_message_event(
    *,
    from_me: bool,
    chat_user: str,
    sender_user: str,
    is_group: bool = False,
    chat_jid: str = "1234@s.whatsapp.net",
    chat_server: str = "s.whatsapp.net",
    sender_server: str = "s.whatsapp.net",
    sender_alt_user: str = "",
    sender_alt_server: str = "",
    msg_id: str = "test-msg-id",
    mentioned_jid: str | None = None,
    quoted_participant: str | None = None,
    quoted_id: str = "",
    message_text: str = "hello",
):
    """Build a minimal MessageEv-like mock for routing tests."""
    source = MagicMock()
    source.IsFromMe = from_me
    source.IsGroup = is_group
    source.Chat = MagicMock()
    source.Chat.User = chat_user
    source.Chat.Server = chat_server
    source.Sender = MagicMock()
    source.Sender.User = sender_user
    source.Sender.Server = sender_server
    # Set explicitly: MagicMock attributes are truthy.
    source.SenderAlt = MagicMock()
    source.SenderAlt.User = sender_alt_user
    source.SenderAlt.Server = sender_alt_server

    info = MagicMock()
    info.ID = msg_id
    info.MessageSource = source
    info.Type = "text"
    info.Timestamp = MagicMock()
    info.Timestamp.seconds = int(time.time()) - 10

    msg = MagicMock()
    msg.conversation = message_text

    ext = MagicMock()
    ext.text = message_text
    has_context = mentioned_jid is not None or quoted_participant is not None
    if has_context:
        ctx = MagicMock()
        ctx.mentionedJID = [mentioned_jid] if mentioned_jid is not None else []
        # Set explicitly: an unset MagicMock attribute would be read as a reply.
        ctx.participant = quoted_participant or ""
        ctx.stanzaID = quoted_id
        ext.contextInfo = ctx
    else:
        ext.contextInfo = None
    ext.HasField = MagicMock(side_effect=lambda f: f == "contextInfo" and has_context)

    msg.extendedTextMessage = ext
    msg.HasField = MagicMock(side_effect=lambda f: f == "extendedTextMessage")

    event = MagicMock()
    event.Message = msg
    event.Info = info
    return event, source, chat_jid


@pytest.fixture
def routing_channel():
    """Channel with self-chat-only, no identity configured; handler and _extract_message mocked."""
    settings = _make_settings(whatsapp_self_chat_only=True)
    ch = WhatsAppChannel(settings)
    ch._own_jid = OWNER_PHONE
    ch._handler = AsyncMock(return_value="ok")
    ch._extract_message = AsyncMock(
        return_value=IncomingMessage(
            user_id=OWNER_PHONE,
            channel="whatsapp",
            text="hello",
            channel_type=ChannelType.WHATSAPP,
            reply_to_message_id="test-msg-id",
        )
    )
    return ch


@pytest.mark.asyncio
class TestWhatsAppRouting:
    async def test_self_chat_responds(self, routing_channel):
        """Owner messages themselves → Pincer responds."""
        ch = routing_channel
        event, source, chat_jid = _make_message_event(
            from_me=True,
            chat_user=OWNER_PHONE,
            sender_user=OWNER_PHONE,
            is_group=False,
            chat_jid=f"{OWNER_PHONE}@s.whatsapp.net",
        )
        jid_effect = [f"{OWNER_PHONE}@s.whatsapp.net", f"{OWNER_PHONE}@s.whatsapp.net"]
        with patch("pincer.channels.whatsapp.Jid2String", side_effect=jid_effect):
            await ch._on_message(MagicMock(), event)
        ch._handler.assert_called_once()
        ch._extract_message.assert_called_once()

    async def test_self_chat_lid_responds(self, routing_channel):
        """Owner messages themselves via LID JID → Pincer responds.

        The sender also has @lid server, so the owner LID is learned
        from source.Sender before _is_self_chat runs.
        """
        ch = routing_channel
        lid_user = "207855026221128"
        event, source, chat_jid = _make_message_event(
            from_me=True,
            chat_user=lid_user,
            sender_user=lid_user,
            is_group=False,
            chat_jid=f"{lid_user}@lid",
            chat_server="lid",
            sender_server="lid",
        )
        jid_effect = [f"{lid_user}@lid", f"{lid_user}@lid"]
        with patch("pincer.channels.whatsapp.Jid2String", side_effect=jid_effect):
            await ch._on_message(MagicMock(), event)
        ch._handler.assert_called_once()
        ch._extract_message.assert_called_once()
        assert ch._own_lid == lid_user

    async def test_outgoing_to_other_lid_ignored(self, routing_channel):
        """Owner sends message to another person via LID JID → Pincer ignores.

        Even though the chat uses @lid, the other person's LID does not
        match the owner's LID, so it is not self-chat.
        """
        ch = routing_channel
        owner_lid = "207855026221128"
        other_lid = "998877665544332"
        ch._own_lid = owner_lid
        event, _, _ = _make_message_event(
            from_me=True,
            chat_user=other_lid,
            sender_user=owner_lid,
            is_group=False,
            chat_jid=f"{other_lid}@lid",
            chat_server="lid",
            sender_server="lid",
        )
        jid_effect = [f"{other_lid}@lid", f"{owner_lid}@lid"]
        with patch("pincer.channels.whatsapp.Jid2String", side_effect=jid_effect):
            await ch._on_message(MagicMock(), event)
        ch._handler.assert_not_called()
        ch._extract_message.assert_not_called()

    async def test_outgoing_to_other_ignored(self, routing_channel):
        """Owner sends message to someone else → Pincer ignores."""
        ch = routing_channel
        event, _, _ = _make_message_event(
            from_me=True,
            chat_user=OTHER_PHONE,
            sender_user=OWNER_PHONE,
            is_group=False,
            chat_jid=f"{OTHER_PHONE}@s.whatsapp.net",
        )
        jid_effect = [f"{OTHER_PHONE}@s.whatsapp.net", f"{OTHER_PHONE}@s.whatsapp.net"]
        with patch("pincer.channels.whatsapp.Jid2String", side_effect=jid_effect):
            await ch._on_message(MagicMock(), event)
        ch._handler.assert_not_called()
        ch._extract_message.assert_not_called()

    async def test_incoming_dm_self_chat_only_ignored(self, routing_channel):
        """With self_chat_only=True, an incoming DM is always ignored, regardless of identity config."""
        ch = routing_channel
        event, _, _ = _make_message_event(
            from_me=False,
            chat_user=OWNER_PHONE,
            sender_user=OTHER_PHONE,
            is_group=False,
        )
        await ch._on_message(MagicMock(), event)
        ch._handler.assert_not_called()
        ch._extract_message.assert_not_called()

    async def test_incoming_dm_self_chat_only_ignored_with_identity_configured(self):
        """self_chat_only=True still blocks the DM even when an identity map exists."""
        settings = _make_settings(whatsapp_self_chat_only=True)
        ch = WhatsAppChannel(settings, identity=AsyncMock())
        ch._own_jid = OWNER_PHONE
        ch._handler = AsyncMock(return_value="ok")
        ch._extract_message = AsyncMock(
            return_value=IncomingMessage(
                user_id=OTHER_PHONE,
                channel="whatsapp",
                text="hi",
                channel_type=ChannelType.WHATSAPP,
                reply_to_message_id="x",
            )
        )
        event, _, _ = _make_message_event(
            from_me=False,
            chat_user=OWNER_PHONE,
            sender_user=OTHER_PHONE,
            is_group=False,
        )
        await ch._on_message(MagicMock(), event)
        ch._handler.assert_not_called()
        ch._extract_message.assert_not_called()

    async def test_incoming_dm_guest_rejected_when_identity_configured(self):
        """Sender not in identity map, guests not allowed → rejected."""
        settings = _make_settings(whatsapp_self_chat_only=False)
        settings.whatsapp_guests_allowed = False
        ch = WhatsAppChannel(settings, identity=AsyncMock())
        ch._identity.is_guest = AsyncMock(return_value=True)
        ch._own_jid = OWNER_PHONE
        ch._handler = AsyncMock(return_value="ok")
        ch._extract_message = AsyncMock(
            return_value=IncomingMessage(
                user_id=OTHER_PHONE,
                channel="whatsapp",
                text="hi",
                channel_type=ChannelType.WHATSAPP,
                reply_to_message_id="x",
            )
        )
        event, _, _ = _make_message_event(
            from_me=False,
            chat_user=OWNER_PHONE,
            sender_user=OTHER_PHONE,
            is_group=False,
        )
        await ch._on_message(MagicMock(), event)
        ch._handler.assert_not_called()
        ch._extract_message.assert_not_called()

    async def test_incoming_dm_guest_allowed_when_flag_true(self):
        """Sender not in identity map, guests allowed → responds."""
        settings = _make_settings(whatsapp_self_chat_only=False)
        settings.whatsapp_guests_allowed = True
        ch = WhatsAppChannel(settings, identity=AsyncMock())
        ch._identity.is_guest = AsyncMock(return_value=True)
        ch._own_jid = OWNER_PHONE
        ch._handler = AsyncMock(return_value="ok")
        ch._extract_message = AsyncMock(
            return_value=IncomingMessage(
                user_id=OTHER_PHONE,
                channel="whatsapp",
                text="hi",
                channel_type=ChannelType.WHATSAPP,
                reply_to_message_id="x",
            )
        )
        event, _, _ = _make_message_event(
            from_me=False,
            chat_user=OWNER_PHONE,
            sender_user=OTHER_PHONE,
            is_group=False,
        )
        await ch._on_message(MagicMock(), event)
        ch._handler.assert_called_once()
        ch._identity.is_guest.assert_not_called()

    async def test_incoming_dm_no_identity_map_rejected_fail_closed(self):
        """No IdentityResolver wired in (identity=None) and guests not allowed → WhatsApp
        DMs fail CLOSED without an identity map, unlike Telegram/Signal's no-op contract —
        matches the pre-PR default (empty PINCER_WHATSAPP_DM_ALLOWLIST rejected all DMs)."""
        settings = _make_settings(whatsapp_self_chat_only=False)
        settings.whatsapp_guests_allowed = False
        ch = WhatsAppChannel(settings)
        assert ch._identity is None
        ch._own_jid = OWNER_PHONE
        ch._handler = AsyncMock(return_value="ok")
        ch._extract_message = AsyncMock(
            return_value=IncomingMessage(
                user_id=OTHER_PHONE,
                channel="whatsapp",
                text="hi",
                channel_type=ChannelType.WHATSAPP,
                reply_to_message_id="x",
            )
        )
        event, _, _ = _make_message_event(
            from_me=False,
            chat_user=OWNER_PHONE,
            sender_user=OTHER_PHONE,
            is_group=False,
        )
        await ch._on_message(MagicMock(), event)
        ch._handler.assert_not_called()
        ch._extract_message.assert_not_called()

    async def test_incoming_dm_no_identity_map_allowed_when_guests_allowed_true(self):
        """whatsapp_guests_allowed=True overrides the fail-closed-without-map default too —
        one flag, whether the sender is unmapped or there's no map at all."""
        settings = _make_settings(whatsapp_self_chat_only=False)
        settings.whatsapp_guests_allowed = True
        ch = WhatsAppChannel(settings)
        assert ch._identity is None
        ch._own_jid = OWNER_PHONE
        ch._handler = AsyncMock(return_value="ok")
        ch._extract_message = AsyncMock(
            return_value=IncomingMessage(
                user_id=OTHER_PHONE,
                channel="whatsapp",
                text="hi",
                channel_type=ChannelType.WHATSAPP,
                reply_to_message_id="x",
            )
        )
        event, _, _ = _make_message_event(
            from_me=False,
            chat_user=OWNER_PHONE,
            sender_user=OTHER_PHONE,
            is_group=False,
        )
        await ch._on_message(MagicMock(), event)
        ch._handler.assert_called_once()

    async def test_incoming_dm_identity_present_but_no_config_rejected(self):
        """An IdentityResolver is wired in but has the guest gate off (gated() is False)
        → same fail-closed-without-map behavior as identity=None."""
        settings = _make_settings(whatsapp_self_chat_only=False)
        settings.whatsapp_guests_allowed = False
        ch = WhatsAppChannel(settings, identity=AsyncMock())
        ch._identity.gated = AsyncMock(return_value=False)
        ch._own_jid = OWNER_PHONE
        ch._handler = AsyncMock(return_value="ok")
        ch._extract_message = AsyncMock(
            return_value=IncomingMessage(
                user_id=OTHER_PHONE,
                channel="whatsapp",
                text="hi",
                channel_type=ChannelType.WHATSAPP,
                reply_to_message_id="x",
            )
        )
        event, _, _ = _make_message_event(
            from_me=False,
            chat_user=OWNER_PHONE,
            sender_user=OTHER_PHONE,
            is_group=False,
        )
        await ch._on_message(MagicMock(), event)
        ch._handler.assert_not_called()
        ch._extract_message.assert_not_called()
        ch._identity.is_guest.assert_not_called()

    async def test_incoming_dm_lid_sender_allowed_via_chat_user_candidate(self):
        """sender_phone is an unmapped LID but chat_user is the mapped phone form →
        not a guest (matches IdentityMiddleware's OR-across-candidates resolution),
        so a mapped contact messaging from a LID account is not permanently locked out."""
        settings = _make_settings(whatsapp_self_chat_only=False)
        settings.whatsapp_guests_allowed = False
        ch = WhatsAppChannel(settings, identity=AsyncMock())
        ch._identity.gated = AsyncMock(return_value=True)

        async def fake_is_guest(channel, candidate):
            return candidate != OTHER_PHONE  # only the phone-number form is known

        ch._identity.is_guest = AsyncMock(side_effect=fake_is_guest)
        ch._own_jid = OWNER_PHONE
        ch._handler = AsyncMock(return_value="ok")
        ch._extract_message = AsyncMock(
            return_value=IncomingMessage(
                user_id=OTHER_PHONE,
                channel="whatsapp",
                text="hi",
                channel_type=ChannelType.WHATSAPP,
                reply_to_message_id="x",
            )
        )
        lid_sender = "207855026221128"
        event, _, _ = _make_message_event(
            from_me=False,
            chat_user=OTHER_PHONE,
            sender_user=lid_sender,
            is_group=False,
        )
        await ch._on_message(MagicMock(), event)
        ch._handler.assert_called_once()
        assert ch._identity.is_guest.await_args_list == [
            call(ChannelType.WHATSAPP, lid_sender),
            call(ChannelType.WHATSAPP, OTHER_PHONE),
        ]

    async def test_status_broadcast_ignored(self, routing_channel):
        """Status broadcasts always ignored."""
        ch = routing_channel
        event, _, _ = _make_message_event(
            from_me=True,
            chat_user="status",
            sender_user=OWNER_PHONE,
            is_group=False,
            chat_jid="status@broadcast",
        )
        with patch("pincer.channels.whatsapp.Jid2String", return_value="status@broadcast"):
            await ch._on_message(MagicMock(), event)
        ch._handler.assert_not_called()
        ch._extract_message.assert_not_called()

    async def test_group_without_mention_ignored(self, routing_channel):
        """Group message without @mention or trigger → ignored."""
        ch = routing_channel
        event, _, _ = _make_message_event(
            from_me=False,
            chat_user="group123",
            sender_user=OTHER_PHONE,
            is_group=True,
            message_text="hey everyone",
        )
        await ch._on_message(MagicMock(), event)
        ch._handler.assert_not_called()
        ch._extract_message.assert_not_called()

    async def test_group_with_mention_responds(self, routing_channel):
        """Group message with owner JID in text (mention) → responds."""
        ch = routing_channel
        ch._settings.whatsapp_group_trigger_on_mention = True
        event, _, _ = _make_message_event(
            from_me=False,
            chat_user="group123",
            sender_user=OTHER_PHONE,
            is_group=True,
            message_text=f"hey {OWNER_PHONE} what's up?",
        )
        await ch._on_message(MagicMock(), event)
        ch._handler.assert_called_once()
        ch._extract_message.assert_called_once()

    async def test_group_mention_ignored_by_default(self, routing_channel):
        """Mention without a trigger word, PINCER_WHATSAPP_GROUP_TRIGGER_ON_MENTION off → ignored."""
        ch = routing_channel
        event, _, _ = _make_message_event(
            from_me=False,
            chat_user="group123",
            sender_user=OTHER_PHONE,
            is_group=True,
            mentioned_jid=f"{OWNER_PHONE}@s.whatsapp.net",
            message_text=f"@{OWNER_PHONE} what's up?",
        )
        await ch._on_message(MagicMock(), event)
        ch._handler.assert_not_called()
        ch._extract_message.assert_not_called()

    async def test_group_trigger_word_responds_by_default(self, routing_channel):
        """Trigger word with PINCER_WHATSAPP_GROUP_TRIGGER_ON_MENTION off → responds."""
        ch = routing_channel
        event, _, _ = _make_message_event(
            from_me=False,
            chat_user="group123",
            sender_user=OTHER_PHONE,
            is_group=True,
            message_text="pincer, what's up?",
        )
        await ch._on_message(MagicMock(), event)
        ch._handler.assert_called_once()
        ch._extract_message.assert_called_once()

    async def test_group_reply_to_pincer_responds(self, routing_channel):
        """Reply quoting a message Pincer sent, no trigger word → responds."""
        ch = routing_channel
        ch._remember_pincer_message(MagicMock(ID="3EB0PINCER"))
        event, _, _ = _make_message_event(
            from_me=False,
            chat_user="group123",
            sender_user=OTHER_PHONE,
            is_group=True,
            quoted_participant=f"{OWNER_PHONE}@s.whatsapp.net",
            quoted_id="3EB0PINCER",
            message_text="and tomorrow?",
        )
        await ch._on_message(MagicMock(), event)
        ch._handler.assert_called_once()
        ch._extract_message.assert_called_once()

    async def test_group_reply_to_the_persons_own_message_ignored(self, routing_channel):
        """Shared number: a member replying to the person's own message → ignored."""
        ch = routing_channel
        ch._remember_pincer_message(MagicMock(ID="3EB0PINCER"))
        event, _, _ = _make_message_event(
            from_me=False,
            chat_user="group123",
            sender_user=OTHER_PHONE,
            is_group=True,
            quoted_participant=f"{OWNER_PHONE}@s.whatsapp.net",
            quoted_id="3EB0PERSON",
            message_text="bring wine",
        )
        await ch._on_message(MagicMock(), event)
        ch._handler.assert_not_called()
        ch._extract_message.assert_not_called()

    async def test_group_owner_reply_to_own_message_ignored(self, routing_channel):
        """Owner quoting Pincer's (their own number's) message without a trigger word → ignored."""
        ch = routing_channel
        ch._remember_pincer_message(MagicMock(ID="3EB0PINCER"))
        event, _, _ = _make_message_event(
            from_me=True,
            chat_user="group123",
            sender_user=OWNER_PHONE,
            is_group=True,
            quoted_participant=f"{OWNER_PHONE}@s.whatsapp.net",
            quoted_id="3EB0PINCER",
            message_text="ha, exactly",
        )
        await ch._on_message(MagicMock(), event)
        ch._handler.assert_not_called()
        ch._extract_message.assert_not_called()

    async def test_group_mention_guest_rejected_when_identity_configured(self):
        """Group mention from a sender not in the identity map, guests not allowed → rejected."""
        settings = _make_settings(whatsapp_self_chat_only=False)
        settings.whatsapp_guests_allowed = False
        ch = WhatsAppChannel(settings, identity=AsyncMock())
        ch._identity.is_guest = AsyncMock(return_value=True)
        ch._own_jid = OWNER_PHONE
        ch._handler = AsyncMock(return_value="ok")
        ch._extract_message = AsyncMock(
            return_value=IncomingMessage(
                user_id=OTHER_PHONE,
                channel="whatsapp",
                text="hi",
                channel_type=ChannelType.WHATSAPP,
                reply_to_message_id="x",
            )
        )
        event, _, _ = _make_message_event(
            from_me=False,
            chat_user="group123",
            sender_user=OTHER_PHONE,
            is_group=True,
            message_text="pincer, what's up?",
        )
        await ch._on_message(MagicMock(), event)
        ch._handler.assert_not_called()
        ch._extract_message.assert_not_called()
        # Only the sender is a candidate — the group JID (chat_user) must never
        # be checked, since it isn't an identity alias of the sender the way it
        # is for DMs (see test_group_mention_guest_rejected_after_member_backlinked).
        assert ch._identity.is_guest.await_args_list == [
            call(ChannelType.WHATSAPP, OTHER_PHONE),
        ]

    async def test_group_mention_guest_rejected_after_member_backlinked(self):
        """Regression for PR #182 review r3893141982: a mapped member posting in
        a group previously caused IdentityMiddleware to back-link the group JID
        onto their identity. Because the guest gate ORs across candidates, that
        made the group JID itself read as "mapped", letting every other unmapped
        sender in the group bypass the gate. Simulate that persisted back-link
        (is_guest(group JID) → False) and confirm an unmapped sender is still
        rejected, i.e. the group JID must never be consulted at all."""
        settings = _make_settings(whatsapp_self_chat_only=False)
        settings.whatsapp_guests_allowed = False
        ch = WhatsAppChannel(settings, identity=AsyncMock())

        async def fake_is_guest(channel, candidate):
            if candidate == "group123":
                return False  # simulates a prior back-link from a mapped member
            return candidate != OWNER_PHONE  # only the owner is actually mapped

        ch._identity.is_guest = AsyncMock(side_effect=fake_is_guest)
        ch._own_jid = OWNER_PHONE
        ch._handler = AsyncMock(return_value="ok")
        ch._extract_message = AsyncMock(
            return_value=IncomingMessage(
                user_id=OTHER_PHONE,
                channel="whatsapp",
                text="hi",
                channel_type=ChannelType.WHATSAPP,
                reply_to_message_id="x",
            )
        )
        event, _, _ = _make_message_event(
            from_me=False,
            chat_user="group123",
            sender_user=OTHER_PHONE,
            is_group=True,
            message_text="pincer, what's up?",
        )
        await ch._on_message(MagicMock(), event)
        ch._handler.assert_not_called()
        ch._extract_message.assert_not_called()
        assert ch._identity.is_guest.await_args_list == [
            call(ChannelType.WHATSAPP, OTHER_PHONE),
        ]

    async def test_group_message_does_not_set_alt_user_ids(self, routing_channel):
        """The group JID must never be exposed as an alt_user_ids candidate —
        IdentityMiddleware back-links unresolved candidates onto whoever matched,
        so leaking the group JID here is what causes the bypass above."""
        ch = routing_channel
        event, _, _ = _make_message_event(
            from_me=False,
            chat_user="group123",
            sender_user=OTHER_PHONE,
            is_group=True,
            message_text="pincer, what's up?",
        )
        await ch._on_message(MagicMock(), event)
        ch._handler.assert_called_once()
        incoming = ch._extract_message.return_value
        assert incoming.alt_user_ids == []

    async def test_group_mention_guest_allowed_when_flag_true(self):
        """Group mention from a sender not in the identity map, guests allowed → responds."""
        settings = _make_settings(whatsapp_self_chat_only=False)
        settings.whatsapp_guests_allowed = True
        ch = WhatsAppChannel(settings, identity=AsyncMock())
        ch._identity.is_guest = AsyncMock(return_value=True)
        ch._own_jid = OWNER_PHONE
        ch._handler = AsyncMock(return_value="ok")
        ch._extract_message = AsyncMock(
            return_value=IncomingMessage(
                user_id=OTHER_PHONE,
                channel="whatsapp",
                text="hi",
                channel_type=ChannelType.WHATSAPP,
                reply_to_message_id="x",
            )
        )
        event, _, _ = _make_message_event(
            from_me=False,
            chat_user="group123",
            sender_user=OTHER_PHONE,
            is_group=True,
            message_text="pincer, what's up?",
        )
        await ch._on_message(MagicMock(), event)
        ch._handler.assert_called_once()
        ch._identity.is_guest.assert_not_called()

    async def test_group_mention_no_identity_map_accepts_any_sender(self):
        """No IdentityResolver wired in (identity=None) → group-mention guest gate is a
        no-op, unlike DMs. Pre-PR groups had no allowlist at all (just the @mention
        requirement), so no-op-without-map is not a regression for groups."""
        settings = _make_settings(whatsapp_self_chat_only=False)
        settings.whatsapp_guests_allowed = False
        ch = WhatsAppChannel(settings)
        assert ch._identity is None
        ch._own_jid = OWNER_PHONE
        ch._handler = AsyncMock(return_value="ok")
        ch._extract_message = AsyncMock(
            return_value=IncomingMessage(
                user_id=OTHER_PHONE,
                channel="whatsapp",
                text="hi",
                channel_type=ChannelType.WHATSAPP,
                reply_to_message_id="x",
            )
        )
        event, _, _ = _make_message_event(
            from_me=False,
            chat_user="group123",
            sender_user=OTHER_PHONE,
            is_group=True,
            message_text="pincer, what's up?",
        )
        await ch._on_message(MagicMock(), event)
        ch._handler.assert_called_once()

    async def test_group_mention_from_owner_from_me_responds(self, routing_channel):
        """Owner's own number posts a mention in a group (from_me=True) → responds.

        Regression test: this previously hit Rule 3's unconditional
        `if is_from_me: return` before the mention check ever ran, so the
        owner could never summon Pincer in a group when Pincer is linked to
        the owner's own WhatsApp number.
        """
        ch = routing_channel
        ch._settings.whatsapp_group_trigger_on_mention = True
        event, _, _ = _make_message_event(
            from_me=True,
            chat_user="group123",
            sender_user=OWNER_PHONE,
            is_group=True,
            message_text=f"hey {OWNER_PHONE} what's up?",
        )
        await ch._on_message(MagicMock(), event)
        ch._handler.assert_called_once()
        ch._extract_message.assert_called_once()

    async def test_group_from_me_without_mention_still_ignored(self, routing_channel):
        """Owner's own number posts in a group without a mention/trigger → still ignored."""
        ch = routing_channel
        event, _, _ = _make_message_event(
            from_me=True,
            chat_user="group123",
            sender_user=OWNER_PHONE,
            is_group=True,
            message_text="hey everyone",
        )
        await ch._on_message(MagicMock(), event)
        ch._handler.assert_not_called()
        ch._extract_message.assert_not_called()

    async def test_echo_of_own_message_ignored(self, routing_channel):
        """Message ID in recent_sent_ids is skipped (echo prevention)."""
        ch = routing_channel
        ch._recent_sent_ids.add("echo-msg-id")
        event, _, _ = _make_message_event(
            from_me=True,
            chat_user=OWNER_PHONE,
            sender_user=OWNER_PHONE,
            is_group=False,
            msg_id="echo-msg-id",
            chat_jid=f"{OWNER_PHONE}@s.whatsapp.net",
        )
        jid_effect = [f"{OWNER_PHONE}@s.whatsapp.net", f"{OWNER_PHONE}@s.whatsapp.net"]
        with patch("pincer.channels.whatsapp.Jid2String", side_effect=jid_effect):
            await ch._on_message(MagicMock(), event)
        ch._handler.assert_not_called()
        ch._extract_message.assert_not_called()
        assert "echo-msg-id" not in ch._recent_sent_ids


def _pn_client(pn_user: str = "", error: Exception | None = None):
    """A client whose whatsmeow store maps a LID to `pn_user` ("" = unknown)."""
    client = MagicMock()
    client.get_pn_from_lid = AsyncMock(
        side_effect=error, return_value=MagicMock(User=pn_user, Server="s.whatsapp.net" if pn_user else "")
    )
    client.send_message = AsyncMock()
    return client


def _promoting_channel():
    """Guests disallowed; the identity map knows OTHER_PHONE as a placeholder,
    and promote_channel_id swaps in the LID, like the real resolver."""
    settings = _make_settings(whatsapp_self_chat_only=False)
    settings.whatsapp_guests_allowed = False
    ch = WhatsAppChannel(settings, identity=AsyncMock())
    ch._identity.gated = AsyncMock(return_value=True)
    known = {OTHER_PHONE}

    async def fake_promote(channel, real_id, placeholders):
        if any(p in known for p in placeholders):
            known.difference_update(placeholders)
            known.add(real_id)
            return "tom"
        return None

    async def fake_is_guest(channel, candidate):
        return candidate not in known

    ch._identity.promote_channel_id = AsyncMock(side_effect=fake_promote)
    ch._identity.is_guest = AsyncMock(side_effect=fake_is_guest)
    ch._own_jid = OWNER_PHONE
    ch._handler = AsyncMock(return_value="ok")
    ch._extract_message = AsyncMock(
        return_value=IncomingMessage(
            user_id=TOM_LID,
            channel="whatsapp",
            text="hi",
            channel_type=ChannelType.WHATSAPP,
            reply_to_message_id="x",
        )
    )
    return ch


def _lid_dm(**kwargs):
    event, _, _ = _make_message_event(
        from_me=False,
        chat_user=TOM_LID,
        sender_user=TOM_LID,
        chat_server="lid",
        sender_server="lid",
        chat_jid=f"{TOM_LID}@lid",
        **kwargs,
    )
    return event


@pytest.mark.asyncio
class TestLidPromotion:
    """A contact seeded by phone is re-keyed to their LID on their first message."""

    async def test_lid_dm_with_sender_alt_is_promoted_and_routed(self):
        ch = _promoting_channel()
        client = _pn_client()

        await ch._on_message(client, _lid_dm(sender_alt_user=OTHER_PHONE, sender_alt_server="s.whatsapp.net"))

        ch._identity.promote_channel_id.assert_awaited_once_with(ChannelType.WHATSAPP, TOM_LID, [OTHER_PHONE])
        client.get_pn_from_lid.assert_not_called()
        ch._handler.assert_called_once()
        # The phone is not offered to the middleware, which would link it back.
        incoming = ch._handler.await_args.args[0]
        assert OTHER_PHONE not in (incoming.alt_user_ids or [])

    async def test_lid_dm_falls_back_to_the_store(self):
        ch = _promoting_channel()
        client = _pn_client(OTHER_PHONE)

        await ch._on_message(client, _lid_dm())

        client.get_pn_from_lid.assert_awaited_once()
        ch._identity.promote_channel_id.assert_awaited_once_with(ChannelType.WHATSAPP, TOM_LID, [OTHER_PHONE])
        ch._handler.assert_called_once()

    async def test_store_lookup_failure_is_treated_as_guest(self):
        ch = _promoting_channel()
        client = _pn_client(error=RuntimeError("GetJIDFromStoreError"))

        await ch._on_message(client, _lid_dm())

        ch._identity.promote_channel_id.assert_not_called()
        ch._handler.assert_not_called()

    async def test_second_message_skips_the_lookup(self):
        ch = _promoting_channel()
        client = _pn_client(OTHER_PHONE)

        await ch._on_message(client, _lid_dm(msg_id="m1"))
        await ch._on_message(client, _lid_dm(msg_id="m2"))

        client.get_pn_from_lid.assert_awaited_once()
        ch._identity.promote_channel_id.assert_awaited_once()
        assert ch._handler.await_count == 2

    async def test_group_mention_promotes_the_sender_not_the_group(self):
        ch = _promoting_channel()
        client = _pn_client()
        event, _, _ = _make_message_event(
            from_me=False,
            chat_user="120363000000000000",
            chat_server="g.us",
            sender_user=TOM_LID,
            sender_server="lid",
            sender_alt_user=OTHER_PHONE,
            sender_alt_server="s.whatsapp.net",
            is_group=True,
            message_text="pincer, what's up?",
        )

        await ch._on_message(client, event)

        ch._identity.promote_channel_id.assert_awaited_once_with(ChannelType.WHATSAPP, TOM_LID, [OTHER_PHONE])
        assert ch._identity.is_guest.await_args_list == [call(ChannelType.WHATSAPP, TOM_LID)]
        ch._handler.assert_called_once()

    async def test_store_miss_is_retried_on_the_next_message(self):
        """No SenderAlt and an empty store: not marked done, so a later message
        that carries SenderAlt still promotes."""
        ch = _promoting_channel()
        client = _pn_client()

        await ch._on_message(client, _lid_dm(msg_id="m1"))
        ch._handler.assert_not_called()

        await ch._on_message(
            client, _lid_dm(msg_id="m2", sender_alt_user=OTHER_PHONE, sender_alt_server="s.whatsapp.net")
        )
        ch._identity.promote_channel_id.assert_awaited_once_with(ChannelType.WHATSAPP, TOM_LID, [OTHER_PHONE])
        ch._handler.assert_called_once()

    async def test_failed_promotion_is_retried_on_the_next_message(self):
        ch = _promoting_channel()
        promote = ch._identity.promote_channel_id.side_effect
        failures = [TimeoutError("seeding")]

        async def fail_once(*args):
            if failures:
                raise failures.pop()
            return await promote(*args)

        ch._identity.promote_channel_id.side_effect = fail_once
        client = _pn_client(OTHER_PHONE)

        await ch._on_message(client, _lid_dm(msg_id="m1"))
        ch._handler.assert_not_called()

        await ch._on_message(client, _lid_dm(msg_id="m2"))
        assert ch._identity.promote_channel_id.await_count == 2
        ch._handler.assert_called_once()

    async def test_concurrent_first_messages_share_one_lookup(self):
        ch = _promoting_channel()
        client = _pn_client(OTHER_PHONE)
        release = asyncio.Event()
        pn = client.get_pn_from_lid.return_value

        async def slow_lookup(_jid):
            await release.wait()
            return pn

        client.get_pn_from_lid.side_effect = slow_lookup
        first = asyncio.create_task(ch._on_message(client, _lid_dm(msg_id="m1")))
        second = asyncio.create_task(ch._on_message(client, _lid_dm(msg_id="m2")))
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(first, second)

        client.get_pn_from_lid.assert_awaited_once()
        ch._identity.promote_channel_id.assert_awaited_once()
        assert ch._handler.await_count == 2
        assert not ch._lid_checks

    async def test_unmentioned_group_message_is_not_looked_up(self):
        ch = _promoting_channel()
        client = _pn_client(OTHER_PHONE)
        event, _, _ = _make_message_event(
            from_me=False,
            chat_user="120363000000000000",
            chat_server="g.us",
            sender_user=TOM_LID,
            sender_server="lid",
            is_group=True,
            message_text="just chatting",
        )

        await ch._on_message(client, event)

        client.get_pn_from_lid.assert_not_called()
        ch._identity.promote_channel_id.assert_not_called()

    async def test_self_chat_only_dm_is_not_looked_up(self):
        ch = _promoting_channel()
        ch._settings.whatsapp_self_chat_only = True
        client = _pn_client(OTHER_PHONE)

        await ch._on_message(client, _lid_dm())

        client.get_pn_from_lid.assert_not_called()
        ch._handler.assert_not_called()

    async def test_pn_addressed_sender_is_not_looked_up(self):
        ch = _promoting_channel()
        client = _pn_client()
        event, _, _ = _make_message_event(from_me=False, chat_user=OTHER_PHONE, sender_user=OTHER_PHONE)

        await ch._on_message(client, event)

        ch._identity.promote_channel_id.assert_not_called()
        client.get_pn_from_lid.assert_not_called()
        ch._handler.assert_called_once()


@pytest.fixture
def captured(monkeypatch):
    """build_jid returning "user@server" strings."""
    # Other test files del+reimport the module: patch the class's own globals.
    wa_globals = WhatsAppChannel._jid_for.__globals__
    calls: list[tuple] = []

    def fake_build_jid(user, server=None):
        calls.append((user, server))
        return f"{user}@{server or 's.whatsapp.net'}"

    monkeypatch.setitem(wa_globals, "build_jid", fake_build_jid)
    return calls


@pytest.mark.asyncio
class TestGroupReplyTarget:
    """A group is a reply target only while its message is being handled, so a
    later proactive send to the sender never lands in the group."""

    def _group_event(self, text="pincer, what's up?"):
        event, _, _ = _make_message_event(
            from_me=False,
            chat_user="120363000000000000",
            chat_server="g.us",
            sender_user=TOM_LID,
            sender_server="lid",
            is_group=True,
            message_text=text,
        )
        return event

    async def test_prompts_go_to_the_group_only_while_handling(self, captured):
        ch = _promoting_channel()
        ch._client = _pn_client(OTHER_PHONE)
        during: list[str] = []

        async def handler(_incoming):
            during.append(await ch._jid_for(TOM_LID))
            return "ok"

        ch._handler = AsyncMock(side_effect=handler)
        await ch._on_message(ch._client, self._group_event())

        assert during == ["120363000000000000@g.us"]
        assert ch._reply_targets[TOM_LID] == (TOM_LID, "lid")
        assert _active_group.get() is None
        assert await ch._jid_for(TOM_LID) == f"{TOM_LID}@lid"

    async def test_group_target_is_dropped_when_the_handler_fails(self, captured):
        ch = _promoting_channel()
        ch._client = _pn_client(OTHER_PHONE)
        ch._handler = AsyncMock(side_effect=RuntimeError("boom"))

        await ch._on_message(ch._client, self._group_event())

        assert _active_group.get() is None

    async def test_a_failed_turn_is_answered_in_the_group(self, captured):
        """Issue #345: a turn that raised was only logged, and the user got nothing."""
        ch = _promoting_channel()
        ch._client = _pn_client(OTHER_PHONE)
        ch._client.edit_message = AsyncMock()
        ch._progress[TOM_LID] = {"id": "P1", "jid": "g", "tools": ["google__update_event"]}
        ch._handler = AsyncMock(side_effect=RuntimeError("boom"))

        await ch._on_message(ch._client, self._group_event())

        ch._client.send_message.assert_awaited_once_with("120363000000000000@g.us", TURN_FAILED_TEXT)
        ch._client.edit_message.assert_awaited_once()
        assert ch._client.edit_message.await_args.args[2].conversation == "⚠️ Stopped — 1 step(s)"
        assert TOM_LID not in ch._progress

    async def test_a_reply_that_cannot_be_sent_is_reported(self, captured):
        """The turn's work is done: silence, or a "Done" bubble, would hide that the answer was lost."""
        ch = _promoting_channel()
        ch._client = _pn_client(OTHER_PHONE)
        ch._client.edit_message = AsyncMock()
        ch._client.send_message = AsyncMock(side_effect=[RuntimeError("socket closed"), None])
        ch._progress[TOM_LID] = {"id": "P1", "jid": "g", "tools": ["google__update_event"]}
        ch._handler = AsyncMock(return_value="Moved to 16:00.")

        await ch._on_message(ch._client, self._group_event())

        sent = [c.args for c in ch._client.send_message.await_args_list]
        assert [jid for jid, _ in sent] == ["120363000000000000@g.us"] * 2
        assert "couldn't deliver" in sent[1][1]
        assert ch._client.edit_message.await_args.args[2].conversation == "⚠️ Stopped — 1 step(s)"

    async def test_a_failed_turn_is_answered_in_the_dm(self, captured):
        ch = _promoting_channel()
        ch._client = _pn_client(OTHER_PHONE)
        ch._handler = AsyncMock(side_effect=RuntimeError("boom"))
        event, _, _ = _make_message_event(
            from_me=False, chat_user=TOM_LID, chat_server="lid", sender_user=TOM_LID, sender_server="lid"
        )

        await ch._on_message(ch._client, event)

        ch._client.send_message.assert_awaited_once_with(f"{TOM_LID}@lid", TURN_FAILED_TEXT)

    async def test_send_from_another_task_skips_the_group(self, captured):
        """A scheduler reminder sent while the sender's group message is being
        handled goes to their DM, not the group."""
        ch = _promoting_channel()
        ch._client = _pn_client(OTHER_PHONE)
        entered, release = asyncio.Event(), asyncio.Event()

        async def handler(_incoming):
            entered.set()
            await release.wait()
            return None

        ch._handler = AsyncMock(side_effect=handler)
        handling = asyncio.create_task(ch._on_message(ch._client, self._group_event()))
        await asyncio.wait_for(entered.wait(), 5)

        reminder = asyncio.create_task(ch._jid_for(TOM_LID))
        assert await reminder == f"{TOM_LID}@lid"

        release.set()
        await handling

    async def test_concurrent_dm_skips_the_group(self, captured):
        ch = _promoting_channel()
        ch._client = _pn_client(OTHER_PHONE)
        entered, release = asyncio.Event(), asyncio.Event()
        dm_targets: list[str] = []

        async def handler(_incoming):
            if not entered.is_set():
                entered.set()
                await release.wait()
            else:
                dm_targets.append(await ch._jid_for(TOM_LID))
            return None

        ch._handler = AsyncMock(side_effect=handler)
        group = asyncio.create_task(ch._on_message(ch._client, self._group_event()))
        await asyncio.wait_for(entered.wait(), 5)

        await ch._on_message(ch._client, _lid_dm())
        assert dm_targets == [f"{TOM_LID}@lid"]

        release.set()
        await group

    async def test_group_message_learns_the_senders_lid_address(self, captured):
        """A contact who only writes in groups still gets reminders on "@lid"."""
        ch = _promoting_channel()
        ch._client = _pn_client()
        ch._not_lids.add(TOM_LID)

        await ch._on_message(ch._client, self._group_event(text="just chatting"))

        assert ch._reply_targets[TOM_LID] == (TOM_LID, "lid")
        assert ch._reply_targets[TOM_LID] != ("120363000000000000", "g.us")
        assert TOM_LID not in ch._not_lids
        assert await ch._jid_for(TOM_LID) == f"{TOM_LID}@lid"

    async def test_dm_still_sets_the_target(self, captured):
        ch = _promoting_channel()
        client = _pn_client(OTHER_PHONE)

        await ch._on_message(client, _lid_dm())

        assert ch._reply_targets[TOM_LID] == (TOM_LID, "lid")


GROUP = "120363000000000000"
PROMPT_ID = "3EB0PROMPT"


def _reaction_event(*, sender_user: str, emoji: str, target_id: str = PROMPT_ID, chat_user: str = GROUP, **kwargs):
    """A reaction on *target_id*, built on a text event with the text cleared."""
    event, _, _ = _make_message_event(
        chat_user=chat_user,
        sender_user=sender_user,
        is_group=kwargs.pop("is_group", True),
        from_me=kwargs.pop("from_me", False),
        **kwargs,
    )
    msg = event.Message
    msg.conversation = ""
    msg.reactionMessage.key.ID = target_id
    msg.reactionMessage.text = emoji
    msg.HasField = MagicMock(side_effect=lambda f: f == "reactionMessage")
    return event


def _group_text(text: str, *, sender_user: str = OTHER_PHONE, chat_user: str = GROUP, **kwargs):
    event, _, _ = _make_message_event(
        from_me=kwargs.pop("from_me", False),
        chat_user=chat_user,
        chat_server="g.us",
        sender_user=sender_user,
        is_group=True,
        message_text=text,
        **kwargs,
    )
    return event


async def _pending_approval(
    ch, requester: str = OTHER_PHONE, group: str | None = GROUP, requested_by: str | None = None
) -> asyncio.Task:
    """Start request_approval as if the agent were handling *requester*'s message in *group*."""
    ch._client = MagicMock()
    ch._client.send_message = AsyncMock(return_value=MagicMock(ID=PROMPT_ID))
    token = _active_group.set((requester, (group, "g.us"))) if group else None
    try:
        task = asyncio.create_task(
            ch.request_approval(requester, "google__send_message", {"to": "me"}, requested_by=requested_by)
        )
    finally:
        if token is not None:
            _active_group.reset(token)
    for _ in range(100):
        if requester in ch._pending_approvals:
            break
        await asyncio.sleep(0)
    assert requester in ch._pending_approvals
    return task


async def _still_pending(task: asyncio.Task) -> bool:
    await asyncio.sleep(0.01)
    pending = not task.done()
    task.cancel()
    return pending


@pytest.mark.asyncio
class TestGroupApproval:
    """Answers to an approval prompt in a group reach it without a trigger word,
    and only from the member who asked."""

    async def test_prompt_explains_how_to_answer_in_a_group(self, routing_channel):
        task = await _pending_approval(routing_channel)
        prompt = routing_channel._client.send_message.await_args.args[1]
        assert "react 👍 / 👎 (within 2 min)" in prompt
        assert routing_channel._pending_approvals[OTHER_PHONE].chat == (GROUP, "g.us")
        await _still_pending(task)

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("yes", ApprovalOutcome.APPROVED),
            ("Yes!", ApprovalOutcome.APPROVED),
            ("pincer yes", ApprovalOutcome.APPROVED),
            (f"@{OWNER_PHONE} yes", ApprovalOutcome.APPROVED),
            ("no", ApprovalOutcome.DENIED),
            ("pincer, no thanks", ApprovalOutcome.DENIED),
        ],
    )
    async def test_text_answer_from_requester_resolves(self, routing_channel, text, expected):
        ch = routing_channel
        task = await _pending_approval(ch)
        mention = f"{OWNER_PHONE}@s.whatsapp.net" if text.startswith("@") else None

        await ch._on_message(ch._client, _group_text(text, mentioned_jid=mention))

        assert await asyncio.wait_for(task, 1) is expected
        ch._handler.assert_not_called()
        assert OTHER_PHONE not in ch._pending_approvals

    @pytest.mark.parametrize("emoji", ["👍", "👍🏽", "❤️", "🙏"])
    async def test_reaction_from_requester_approves(self, routing_channel, emoji):
        ch = routing_channel
        task = await _pending_approval(ch)

        await ch._on_message(ch._client, _reaction_event(sender_user=OTHER_PHONE, emoji=emoji))

        assert await asyncio.wait_for(task, 1) is ApprovalOutcome.APPROVED
        assert PROMPT_ID not in ch._approval_prompt_ids

    async def test_thumbs_down_reaction_denies(self, routing_channel):
        ch = routing_channel
        task = await _pending_approval(ch)

        await ch._on_message(ch._client, _reaction_event(sender_user=OTHER_PHONE, emoji="👎🏿"))

        assert await asyncio.wait_for(task, 1) is ApprovalOutcome.DENIED

    async def test_reaction_from_another_member_is_ignored(self, routing_channel, caplog):
        ch = routing_channel
        task = await _pending_approval(ch)

        with caplog.at_level("INFO", logger="pincer.channels.whatsapp"):
            await ch._on_message(ch._client, _reaction_event(sender_user="4915100000000", emoji="👍"))

        assert await _still_pending(task)
        assert any("only" in r.getMessage() and OTHER_PHONE in r.getMessage() for r in caplog.records)

    async def test_text_from_another_member_is_ignored(self, routing_channel):
        ch = routing_channel
        task = await _pending_approval(ch)

        await ch._on_message(ch._client, _group_text("yes", sender_user="4915100000000"))

        assert await _still_pending(task)
        ch._handler.assert_not_called()

    async def test_owner_reaction_from_own_number_approves(self, routing_channel):
        """Pincer on the owner's own number: the owner's reaction is from_me."""
        ch = routing_channel
        task = await _pending_approval(ch, requester=OWNER_PHONE)

        await ch._on_message(ch._client, _reaction_event(sender_user=OWNER_PHONE, emoji="👍", from_me=True))

        assert await asyncio.wait_for(task, 1) is ApprovalOutcome.APPROVED

    async def test_owner_plain_yes_from_own_number_approves(self, routing_channel):
        ch = routing_channel
        task = await _pending_approval(ch, requester=OWNER_PHONE)

        await ch._on_message(ch._client, _group_text("yes", sender_user=OWNER_PHONE, from_me=True))

        assert await asyncio.wait_for(task, 1) is ApprovalOutcome.APPROVED

    async def test_yes_in_another_group_does_not_answer(self, routing_channel):
        ch = routing_channel
        task = await _pending_approval(ch)

        await ch._on_message(ch._client, _group_text("yes", chat_user="120363999999999999"))

        assert await _still_pending(task)
        ch._handler.assert_not_called()

    async def test_unrelated_text_goes_through_the_gate(self, routing_channel, caplog):
        ch = routing_channel
        task = await _pending_approval(ch)

        with caplog.at_level("INFO", logger="pincer.channels.whatsapp"):
            await ch._on_message(ch._client, _group_text("see you all tomorrow"))
        ch._handler.assert_not_called()
        assert any("approval is pending" in r.getMessage() for r in caplog.records)
        assert ch._client.send_message.await_count == 1  # just the prompt

        assert await _still_pending(task)

    @pytest.mark.parametrize("text", ["ok guys, see you at 8", "no idea what you mean, Anna"])
    async def test_group_chatter_starting_with_yes_or_no_does_not_answer(self, routing_channel, text):
        ch = routing_channel
        task = await _pending_approval(ch)

        await ch._on_message(ch._client, _group_text(text))

        assert await _still_pending(task)
        ch._handler.assert_not_called()

    async def test_message_to_pincer_while_pending_reasks(self, routing_channel):
        """A triggered message that isn't an answer re-asks instead of starting a second run."""
        ch = routing_channel
        task = await _pending_approval(ch)

        await ch._on_message(ch._client, _group_text("pincer, what does that tool do?"))

        ch._handler.assert_not_called()
        assert ch._client.send_message.await_args.args[1] == "Please reply *yes* or *no*."
        assert await _still_pending(task)

    async def test_reaction_from_requesters_other_id_approves(self, routing_channel):
        """The requester asked under their phone number; the reaction arrives LID-addressed."""
        ch = routing_channel
        task = await _pending_approval(ch, requester=OTHER_PHONE)

        event = _reaction_event(
            sender_user=TOM_LID,
            sender_server="lid",
            sender_alt_user=OTHER_PHONE,
            sender_alt_server="s.whatsapp.net",
            emoji="👍",
        )
        await ch._on_message(ch._client, event)

        assert await asyncio.wait_for(task, 1) is ApprovalOutcome.APPROVED

    async def test_voice_note_answer_in_group(self, routing_channel):
        ch = routing_channel
        task = await _pending_approval(ch)
        ch._extract_message.return_value = IncomingMessage(
            user_id=OTHER_PHONE, channel="whatsapp", text="Yes.", channel_type=ChannelType.WHATSAPP
        )
        event = _group_text("")
        event.Message.audioMessage.mimetype = "audio/ogg"
        event.Message.HasField = MagicMock(side_effect=lambda f: f == "audioMessage")

        await ch._on_message(ch._client, event)

        assert await asyncio.wait_for(task, 1) is ApprovalOutcome.APPROVED
        ch._handler.assert_not_called()

    async def test_captioned_image_answer_in_group(self, routing_channel):
        ch = routing_channel
        task = await _pending_approval(ch)
        event = _group_text("")
        event.Message.imageMessage.caption = "yes"
        event.Message.HasField = MagicMock(side_effect=lambda f: f == "imageMessage")

        await ch._on_message(ch._client, event)

        assert await asyncio.wait_for(task, 1) is ApprovalOutcome.APPROVED
        ch._extract_message.assert_not_called()

    async def test_echo_of_the_question_does_not_answer_it(self, routing_channel):
        """Pincer on the owner's own number: the question comes back from the owner."""
        ch = routing_channel
        ch._client = MagicMock()
        ch._client.send_message = AsyncMock(return_value=MagicMock(ID="3EB0QUESTION"))
        token = _active_group.set((OWNER_PHONE, (GROUP, "g.us")))
        try:
            task = asyncio.create_task(ch.request_input(OWNER_PHONE, "Which address?"))
        finally:
            _active_group.reset(token)
        for _ in range(100):
            if OWNER_PHONE in ch._pending_inputs:
                break
            await asyncio.sleep(0)

        echo = _group_text("Which address?", sender_user=OWNER_PHONE, from_me=True, msg_id="3EB0QUESTION")
        await ch._on_message(ch._client, echo)
        assert not task.done()

        await ch._on_message(ch._client, _group_text("Home", sender_user=OWNER_PHONE, from_me=True))
        assert await asyncio.wait_for(task, 1) == "Home"

    async def test_second_approval_waits_for_the_first(self, routing_channel):
        ch = routing_channel
        first = await _pending_approval(ch)
        token = _active_group.set((OTHER_PHONE, (GROUP, "g.us")))
        try:
            second = asyncio.create_task(ch.request_approval(OTHER_PHONE, "google__send_message", {"to": "boss"}))
        finally:
            _active_group.reset(token)
        await asyncio.sleep(0.01)
        assert ch._client.send_message.await_count == 1  # only the first prompt so far

        await ch._on_message(ch._client, _group_text("yes"))
        assert await asyncio.wait_for(first, 1) is ApprovalOutcome.APPROVED
        for _ in range(100):
            if ch._client.send_message.await_count == 2 and OTHER_PHONE in ch._pending_approvals:
                break
            await asyncio.sleep(0)
        assert "to=boss" in ch._client.send_message.await_args.args[1]

        await ch._on_message(ch._client, _group_text("no", msg_id="second-answer"))
        assert await asyncio.wait_for(second, 1) is ApprovalOutcome.DENIED
        assert OTHER_PHONE not in ch._pending_approvals

    async def test_approval_and_question_in_different_chats(self, routing_channel):
        """A question in the DM and an approval in a group are answered each in its own chat."""
        ch = routing_channel
        approval = await _pending_approval(ch)
        question = asyncio.create_task(ch.request_input(OTHER_PHONE, "Which address?"))
        for _ in range(100):
            if OTHER_PHONE in ch._pending_inputs:
                break
            await asyncio.sleep(0)
        assert ch._pending_inputs[OTHER_PHONE].chat is None

        dm, _, _ = _make_message_event(
            from_me=False, chat_user=OTHER_PHONE, sender_user=OTHER_PHONE, message_text="Home", msg_id="dm-answer"
        )
        await ch._on_message(ch._client, dm)
        assert await asyncio.wait_for(question, 1) == "Home"

        await ch._on_message(ch._client, _group_text("yes"))
        assert await asyncio.wait_for(approval, 1) is ApprovalOutcome.APPROVED

    async def test_group_yes_does_not_answer_a_direct_chat_prompt(self, routing_channel):
        ch = routing_channel
        task = await _pending_approval(ch, group=None)

        await ch._on_message(ch._client, _group_text("yes"))

        assert await _still_pending(task)


@pytest.mark.asyncio
class TestDirectChatApproval:
    """The self-chat behaviour is unchanged."""

    def _self_chat(self, text: str):
        event, _, _ = _make_message_event(
            from_me=True,
            chat_user=OWNER_PHONE,
            sender_user=OWNER_PHONE,
            message_text=text,
        )
        return event

    async def test_yes_resolves(self, routing_channel):
        ch = routing_channel
        task = await _pending_approval(ch, requester=OWNER_PHONE, group=None)
        prompt = ch._client.send_message.await_args.args[1]
        assert "Reply *yes* / *no*, or react with 👍 / 👎." in prompt

        await ch._on_message(ch._client, self._self_chat("yes please"))

        assert await asyncio.wait_for(task, 1) is ApprovalOutcome.APPROVED
        ch._handler.assert_not_called()

    async def test_other_text_reprompts(self, routing_channel):
        ch = routing_channel
        task = await _pending_approval(ch, requester=OWNER_PHONE, group=None)

        await ch._on_message(ch._client, self._self_chat("maybe later"))

        assert ch._client.send_message.await_args.args[1] == "Please reply *yes* or *no*."
        ch._handler.assert_not_called()
        assert await _still_pending(task)

    async def test_mcp_prompt_needs_its_code(self, routing_channel):
        ch = routing_channel
        task = await _pending_approval(ch, requester=OWNER_PHONE, group=None, requested_by="an MCP client")
        code = ch._pending_approvals[OWNER_PHONE].code
        assert f"*yes {code}*" in ch._client.send_message.await_args.args[1]

        await ch._on_message(ch._client, self._self_chat(f"yes {code}"))

        assert await asyncio.wait_for(task, 1) is ApprovalOutcome.APPROVED
        ch._handler.assert_not_called()

    async def test_bare_yes_during_mcp_prompt_goes_to_the_agent(self, routing_channel):
        """A "yes" meant for the agent's own question must not approve an MCP client's call (PR #423 review)."""
        ch = routing_channel
        task = await _pending_approval(ch, requester=OWNER_PHONE, group=None, requested_by="an MCP client")

        await ch._on_message(ch._client, self._self_chat("yes"))

        ch._handler.assert_called_once()
        sent = [c.args[1] for c in ch._client.send_message.await_args_list]
        assert "Please reply *yes* or *no*." not in sent
        assert await _still_pending(task)

    async def test_uncoded_text_during_mcp_prompt_answers_the_agents_question(self, routing_channel):
        """An MCP prompt must not hide a pending ask_user question (PR #423 review)."""
        ch = routing_channel
        task = await _pending_approval(ch, requester=OWNER_PHONE, group=None, requested_by="an MCP client")
        question = asyncio.create_task(ch.request_input(OWNER_PHONE, "Which city?"))
        for _ in range(100):
            if OWNER_PHONE in ch._pending_inputs:
                break
            await asyncio.sleep(0)

        await ch._on_message(ch._client, self._self_chat("Berlin"))

        assert await asyncio.wait_for(question, 1) == "Berlin"
        ch._handler.assert_not_called()
        assert await _still_pending(task)

    async def test_reaction_answers_mcp_prompt_without_code(self, routing_channel):
        ch = routing_channel
        task = await _pending_approval(ch, requester=OWNER_PHONE, group=None, requested_by="an MCP client")

        reaction = _reaction_event(
            sender_user=OWNER_PHONE, emoji="👍", from_me=True, chat_user=OWNER_PHONE, is_group=False
        )
        await ch._on_message(ch._client, reaction)

        assert await asyncio.wait_for(task, 1) is ApprovalOutcome.APPROVED

    async def test_reprompt_echo_does_not_reprompt_again(self, routing_channel):
        ch = routing_channel
        task = await _pending_approval(ch, requester=OWNER_PHONE, group=None)
        ch._client.send_message.return_value = MagicMock(ID="3EB0REASK")

        await ch._on_message(ch._client, self._self_chat("maybe later"))
        echo, _, _ = _make_message_event(
            from_me=True,
            chat_user=OWNER_PHONE,
            sender_user=OWNER_PHONE,
            message_text="Please reply *yes* or *no*.",
            msg_id="3EB0REASK",
        )
        await ch._on_message(ch._client, echo)

        assert ch._client.send_message.await_count == 2  # the prompt and one re-ask
        assert await _still_pending(task)


@pytest.mark.asyncio
class TestJidForBareLid:
    """Sends with no inbound message this run (scheduler, notifications)."""

    async def test_lid_known_to_the_store_goes_to_lid(self, captured):
        ch = WhatsAppChannel(_make_settings())
        ch._client = _pn_client(OTHER_PHONE)

        assert await ch._jid_for(TOM_LID) == f"{TOM_LID}@lid"
        assert ch._reply_targets[TOM_LID] == (TOM_LID, "lid")
        # Cached: no second store lookup.
        assert await ch._jid_for(TOM_LID) == f"{TOM_LID}@lid"
        ch._client.get_pn_from_lid.assert_awaited_once()

    async def test_unknown_id_keeps_the_default_server(self, captured):
        ch = WhatsAppChannel(_make_settings())
        ch._client = _pn_client()

        assert await ch._jid_for(OTHER_PHONE) == f"{OTHER_PHONE}@s.whatsapp.net"
        assert OTHER_PHONE not in ch._reply_targets
        # The miss is cached: no store lookup on every send.
        assert await ch._jid_for(OTHER_PHONE) == f"{OTHER_PHONE}@s.whatsapp.net"
        ch._client.get_pn_from_lid.assert_awaited_once()

    async def test_store_error_keeps_the_default_server(self, captured):
        ch = WhatsAppChannel(_make_settings())
        ch._client = _pn_client(error=RuntimeError("boom"))

        assert await ch._jid_for(OTHER_PHONE) == f"{OTHER_PHONE}@s.whatsapp.net"
        assert OTHER_PHONE not in ch._not_lids
        # The failure is not cached: once the store answers, the LID is found.
        ch._client = _pn_client(TOM_LID)
        assert await ch._jid_for(OTHER_PHONE) == f"{OTHER_PHONE}@lid"


class TestIsSelfChat:
    def test_self_chat_true_when_chat_user_is_owner(self):
        settings = _make_settings()
        ch = WhatsAppChannel(settings)
        ch._own_jid = OWNER_PHONE
        assert ch._is_self_chat(OWNER_PHONE) is True

    def test_self_chat_false_when_chat_user_is_other(self):
        settings = _make_settings()
        ch = WhatsAppChannel(settings)
        ch._own_jid = OWNER_PHONE
        assert ch._is_self_chat(OTHER_PHONE) is False

    def test_self_chat_false_when_own_jid_not_set(self):
        settings = _make_settings()
        ch = WhatsAppChannel(settings)
        ch._own_jid = None
        assert ch._is_self_chat(OWNER_PHONE) is False

    def test_self_chat_true_for_stored_lid(self):
        """Once the owner LID is learned, it matches by chat_user."""
        settings = _make_settings()
        ch = WhatsAppChannel(settings)
        ch._own_jid = OWNER_PHONE
        ch._own_lid = "207855026221128"
        assert ch._is_self_chat("207855026221128") is True

    def test_self_chat_false_for_other_lid(self):
        """Another person's LID does not match the owner."""
        settings = _make_settings()
        ch = WhatsAppChannel(settings)
        ch._own_jid = OWNER_PHONE
        ch._own_lid = "207855026221128"
        assert ch._is_self_chat("998877665544332") is False

    def test_self_chat_false_for_unknown_lid(self):
        """When owner LID is not yet known, unknown LID user is not self-chat."""
        settings = _make_settings()
        ch = WhatsAppChannel(settings)
        ch._own_jid = OWNER_PHONE
        assert ch._is_self_chat("207855026221128") is False
