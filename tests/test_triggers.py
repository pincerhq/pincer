"""Tests for EventTriggerManager (scheduler/triggers.py)."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from pydantic import SecretStr

from pincer.scheduler.triggers import EventTriggerManager
from pincer.services.settings import SettingsService
from pincer.tools.builtin.email_tools import EmailAccount

_MAILBOX = EmailAccount(
    imap_host="imap.example.com", smtp_host="smtp.example.com", username="u1@example.com", password=SecretStr("pw")
)
_SEEN_MAILBOX = ("u1", _MAILBOX.imap_host, _MAILBOX.imap_port, _MAILBOX.username)


@pytest_asyncio.fixture
async def trigger_mgr(tmp_path):
    db = tmp_path / "triggers.db"
    router = AsyncMock()
    mgr = EventTriggerManager(db_path=db, router=router)
    await mgr.ensure_table()
    return mgr


@pytest.mark.asyncio
class TestEnsureTable:
    async def test_creates_table(self, tmp_path):
        import aiosqlite

        db = tmp_path / "t.db"
        mgr = EventTriggerManager(db_path=db, router=AsyncMock())
        await mgr.ensure_table()

        async with aiosqlite.connect(str(db)) as conn:
            rows = await conn.execute_fetchall(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='pincer_event_triggers'"
            )
        assert rows


@pytest.mark.asyncio
class TestDeduplication:
    async def test_not_processed_initially(self, trigger_mgr):
        result = await trigger_mgr._is_processed("new_email", "uid_001")
        assert result is False

    async def test_mark_and_check(self, trigger_mgr):
        await trigger_mgr._mark_processed("new_email", "uid_001", "user_1", "notified")
        assert await trigger_mgr._is_processed("new_email", "uid_001") is True

    async def test_different_keys_not_confused(self, trigger_mgr):
        await trigger_mgr._mark_processed("new_email", "uid_001", "user_1")
        assert await trigger_mgr._is_processed("new_email", "uid_002") is False

    async def test_different_types_not_confused(self, trigger_mgr):
        await trigger_mgr._mark_processed("new_email", "key_1", "user_1")
        assert await trigger_mgr._is_processed("webhook", "key_1") is False

    async def test_mark_idempotent(self, trigger_mgr):
        await trigger_mgr._mark_processed("new_email", "uid_dup", "u1")
        await trigger_mgr._mark_processed("new_email", "uid_dup", "u1")
        assert await trigger_mgr._is_processed("new_email", "uid_dup") is True


@pytest.mark.asyncio
class TestHandleWebhook:
    async def test_first_call_sends_notification(self, trigger_mgr):
        payload = {"source": "GitHub", "event": "push", "summary": "main branch updated"}
        result = await trigger_mgr.handle_webhook("wh_01", payload, "user_1")
        assert "GitHub" in result
        assert "push" in result
        trigger_mgr._router.send_to_user.assert_awaited_once()

    async def test_duplicate_call_skipped(self, trigger_mgr):
        payload = {"id": "evt_fixed", "source": "Stripe", "event": "payment"}
        await trigger_mgr.handle_webhook("wh_02", payload, "user_1")
        result = await trigger_mgr.handle_webhook("wh_02", payload, "user_1")
        assert result == "Already processed"
        assert trigger_mgr._router.send_to_user.await_count == 1

    async def test_missing_fields_use_defaults(self, trigger_mgr):
        payload = {}
        result = await trigger_mgr.handle_webhook("wh_03", payload, "user_1")
        assert "Unknown" in result
        assert "notification" in result

    async def test_payload_summary_truncated_for_large_payload(self, trigger_mgr):
        big_payload = {"data": "x" * 1000, "id": "big_evt"}
        result = await trigger_mgr.handle_webhook("wh_04", big_payload, "user_1")
        assert len(result) < 2000


@pytest.mark.asyncio
class TestStartStop:
    async def test_stop_cancels_tasks(self, tmp_path):
        db = tmp_path / "s.db"
        router = AsyncMock()
        mgr = EventTriggerManager(db_path=db, router=router)

        await mgr.start()
        assert mgr._running is True
        # The email loop always runs: each pass checks the owner's mailbox.
        assert {t.get_name() for t in mgr._tasks} == {"trigger-email", "trigger-calendar"}
        await mgr.stop()

        assert mgr._running is False
        assert len(mgr._tasks) == 0


@pytest.fixture
def owner_mailbox():
    """The trigger owner has a complete `primary` mailbox."""
    with patch.object(SettingsService, "get_entry", AsyncMock(return_value=_MAILBOX)) as get_entry:
        yield get_entry


@pytest.mark.asyncio
class TestCheckNewEmails:
    async def test_no_user_id_returns_early(self, trigger_mgr):
        fake_settings = MagicMock()
        fake_settings.default_user_id = ""

        with patch("pincer.scheduler.triggers.get_settings", return_value=fake_settings):
            await trigger_mgr._check_new_emails()
        trigger_mgr._router.send_to_user.assert_not_awaited()

    async def test_an_owner_without_a_mailbox_is_not_checked(self, trigger_mgr):
        fake_settings = MagicMock()
        fake_settings.default_user_id = "u1"  # no profile, so no mailbox

        check = AsyncMock(return_value="- UID: 101 Subject: Hello")
        with (
            patch("pincer.scheduler.triggers.get_settings", return_value=fake_settings),
            patch("pincer.tools.builtin.email_tools.tools.email_check", check),
        ):
            await trigger_mgr._check_new_emails()
        check.assert_not_awaited()
        trigger_mgr._router.send_to_user.assert_not_awaited()

    async def test_the_owners_mailbox_is_checked(self, trigger_mgr, owner_mailbox):
        fake_settings = MagicMock()
        fake_settings.default_user_id = "u1"

        check = AsyncMock(return_value="No unread emails in INBOX.")
        with (
            patch("pincer.scheduler.triggers.get_settings", return_value=fake_settings),
            patch("pincer.tools.builtin.email_tools.tools.email_check", check),
        ):
            await trigger_mgr._check_new_emails()
        assert owner_mailbox.await_args.args[1:] == ("u1",)
        assert check.await_args.kwargs["account"] is _MAILBOX

    async def test_error_result_skipped(self, trigger_mgr, owner_mailbox):
        fake_settings = MagicMock()
        fake_settings.default_user_id = "u1"

        with (
            patch("pincer.scheduler.triggers.get_settings", return_value=fake_settings),
            patch("pincer.tools.builtin.email_tools.tools.email_check", return_value="Error: connection refused"),
        ):
            await trigger_mgr._check_new_emails()
        trigger_mgr._router.send_to_user.assert_not_awaited()

    async def test_no_unread_skipped(self, trigger_mgr, owner_mailbox):
        fake_settings = MagicMock()
        fake_settings.default_user_id = "u1"

        with (
            patch("pincer.scheduler.triggers.get_settings", return_value=fake_settings),
            patch("pincer.tools.builtin.email_tools.tools.email_check", return_value="No unread messages"),
        ):
            await trigger_mgr._check_new_emails()
        trigger_mgr._router.send_to_user.assert_not_awaited()

    async def test_first_run_learns_uids(self, trigger_mgr, owner_mailbox):
        fake_settings = MagicMock()
        fake_settings.default_user_id = "u1"
        email_result = "- UID: 101 Subject: Hello\n- UID: 102 Subject: World"

        with (
            patch("pincer.scheduler.triggers.get_settings", return_value=fake_settings),
            patch("pincer.tools.builtin.email_tools.tools.email_check", return_value=email_result),
        ):
            await trigger_mgr._check_new_emails()

        assert trigger_mgr._seen_email_uids == {"101", "102"}
        trigger_mgr._router.send_to_user.assert_not_awaited()

    async def test_new_uid_triggers_notification(self, trigger_mgr, owner_mailbox):
        fake_settings = MagicMock()
        fake_settings.default_user_id = "u1"

        trigger_mgr._seen_email_uids = {"101"}
        trigger_mgr._seen_mailbox = _SEEN_MAILBOX
        email_result = "- UID: 101 Subject: Old\n- UID: 103 Subject: New"

        with (
            patch("pincer.scheduler.triggers.get_settings", return_value=fake_settings),
            patch("pincer.tools.builtin.email_tools.tools.email_check", return_value=email_result),
        ):
            await trigger_mgr._check_new_emails()

        trigger_mgr._router.send_to_user.assert_awaited_once()
        call_args = trigger_mgr._router.send_to_user.call_args
        assert call_args[0][0] == "u1"
        assert "1 new email" in call_args[0][1]

    async def test_another_mailbox_is_learned_quietly(self, trigger_mgr, owner_mailbox):
        fake_settings = MagicMock()
        fake_settings.default_user_id = "u1"
        # UIDs of the owner's previous mailbox: unrelated to the new one's.
        trigger_mgr._seen_email_uids = {"7"}
        trigger_mgr._seen_mailbox = ("u1", "imap.old.example.com", 993, "u1@old.example.com")

        with (
            patch("pincer.scheduler.triggers.get_settings", return_value=fake_settings),
            patch("pincer.tools.builtin.email_tools.tools.email_check", return_value="- UID: 101 Subject: Hi"),
        ):
            await trigger_mgr._check_new_emails()

        trigger_mgr._router.send_to_user.assert_not_awaited()
        assert trigger_mgr._seen_email_uids == {"101"}
        assert trigger_mgr._seen_mailbox == _SEEN_MAILBOX

    async def test_new_mail_after_an_empty_check_is_announced(self, trigger_mgr, owner_mailbox):
        """A switch to a mailbox with nothing unread learns it as empty, so the
        first unread mail that arrives later is new, not learned quietly."""
        fake_settings = MagicMock()
        fake_settings.default_user_id = "u1"
        trigger_mgr._seen_email_uids = {"7"}
        trigger_mgr._seen_mailbox = ("u1", "imap.old.example.com", 993, "u1@old.example.com")

        check = AsyncMock(side_effect=["No unread emails in INBOX.", "- UID: 101 Subject: Hi"])
        with (
            patch("pincer.scheduler.triggers.get_settings", return_value=fake_settings),
            patch("pincer.tools.builtin.email_tools.tools.email_check", check),
        ):
            await trigger_mgr._check_new_emails()
            assert trigger_mgr._seen_email_uids == set()
            await trigger_mgr._check_new_emails()

        trigger_mgr._router.send_to_user.assert_awaited_once()
        assert "1 new email" in trigger_mgr._router.send_to_user.call_args[0][1]

    async def test_a_failed_check_keeps_what_was_seen(self, trigger_mgr, owner_mailbox):
        fake_settings = MagicMock()
        fake_settings.default_user_id = "u1"
        trigger_mgr._seen_email_uids = {"101"}
        trigger_mgr._seen_mailbox = _SEEN_MAILBOX

        with (
            patch("pincer.scheduler.triggers.get_settings", return_value=fake_settings),
            patch("pincer.tools.builtin.email_tools.tools.email_check", return_value="Error checking email: timeout"),
        ):
            await trigger_mgr._check_new_emails()

        assert trigger_mgr._seen_email_uids == {"101"}

    async def test_a_failed_search_keeps_what_was_seen(self, trigger_mgr, owner_mailbox):
        """`IMAP search failed: NO` has no UIDs but is no empty inbox: resetting
        the seen set would announce every still-unread mail as new next pass."""
        fake_settings = MagicMock()
        fake_settings.default_user_id = "u1"
        trigger_mgr._seen_email_uids = {"101"}
        trigger_mgr._seen_mailbox = _SEEN_MAILBOX

        with (
            patch("pincer.scheduler.triggers.get_settings", return_value=fake_settings),
            patch("pincer.tools.builtin.email_tools.tools.email_check", return_value="IMAP search failed: NO"),
        ):
            await trigger_mgr._check_new_emails()

        assert trigger_mgr._seen_email_uids == {"101"}

    @pytest.mark.parametrize("subject", ["No unread notices", "Error: build failed", "re: UID: 999"])
    async def test_a_subject_is_not_read_as_a_sentinel(self, trigger_mgr, owner_mailbox, subject):
        """Subject and From are the sender's text: only email_check's own header
        and UID lines count, so this new mail is announced like any other."""
        fake_settings = MagicMock()
        fake_settings.default_user_id = "u1"
        trigger_mgr._seen_email_uids = {"101"}
        trigger_mgr._seen_mailbox = _SEEN_MAILBOX
        email_result = (
            "Unread: 2 email(s) in INBOX. Showing 2:\n\n"
            f"- UID: 103\n  From: a@example.com\n  Subject: {subject}\n  Date: today\n"
            "- UID: 101\n  From: b@example.com\n  Subject: Old\n  Date: today"
        )

        with (
            patch("pincer.scheduler.triggers.get_settings", return_value=fake_settings),
            patch("pincer.tools.builtin.email_tools.tools.email_check", return_value=email_result),
        ):
            await trigger_mgr._check_new_emails()

        trigger_mgr._router.send_to_user.assert_awaited_once()
        assert "1 new email" in trigger_mgr._router.send_to_user.call_args[0][1]
        assert trigger_mgr._seen_email_uids == {"101", "103"}

    async def test_a_removed_mailbox_forgets_its_uids(self, trigger_mgr):
        fake_settings = MagicMock()
        fake_settings.default_user_id = "u1"  # no profile, so no mailbox
        trigger_mgr._seen_email_uids = {"101"}
        trigger_mgr._seen_mailbox = _SEEN_MAILBOX

        with patch("pincer.scheduler.triggers.get_settings", return_value=fake_settings):
            await trigger_mgr._check_new_emails()

        assert trigger_mgr._seen_email_uids is None
        assert trigger_mgr._seen_mailbox is None


@pytest.mark.asyncio
class TestCheckUpcoming:
    async def test_no_user_id_skips(self, trigger_mgr):
        fake_settings = MagicMock()
        fake_settings.default_user_id = ""

        with patch("pincer.scheduler.triggers.get_settings", return_value=fake_settings):
            await trigger_mgr._check_upcoming()
        trigger_mgr._router.send_to_user.assert_not_awaited()
