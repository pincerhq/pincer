"""Onboarding state on the repository/service layer, on both dialects."""

from __future__ import annotations

import pytest
from support import onboarding_row

from pincer.db.engine import get_engine
from pincer.db.session import session_scope
from pincer.db.types import from_epoch_seconds
from pincer.models.identity import AuthSession, IdentityChannel, IdentityCredential, IdentityPhone, IdentityProfile
from pincer.models.onboarding import Onboarding
from pincer.models.sessions import ChatSession
from pincer.models.settings import RuntimeSetting
from pincer.repositories.identity import profile_owned
from pincer.repositories.sessions import SessionRepository
from pincer.services import onboarding as onboarding_module
from pincer.services.identity import IdentityService
from pincer.services.onboarding import FailedReadsRule, OnboardingService
from pincer.services.sessions import SessionService

_TABLES = [
    IdentityProfile.__table__,
    IdentityChannel.__table__,
    IdentityCredential.__table__,
    IdentityPhone.__table__,
    AuthSession.__table__,
    RuntimeSetting.__table__,  # a merge moves the settings
    ChatSession.__table__,
    Onboarding.__table__,
    *(table for table, _column in profile_owned()),
]

_CONVERSATION = "22222222-2222-4222-8222-222222222222"
_RULE = FailedReadsRule(max_failures=3, pause_s=60.0, run_s=120.0)


@pytest.fixture
async def url(db_url: str):
    engine = get_engine(db_url)
    async with engine.begin() as conn:
        await conn.run_sync(lambda c: Onboarding.metadata.drop_all(c, tables=_TABLES))
        await conn.run_sync(lambda c: Onboarding.metadata.create_all(c, tables=_TABLES))
    yield db_url
    async with engine.begin() as conn:
        await conn.run_sync(lambda c: Onboarding.metadata.drop_all(c, tables=_TABLES))


async def _store_session(
    url: str, session_id: str, *, user_id: str, channel: str = "web", metadata: str = "{}", created_at: float = 1.0
) -> None:
    await SessionService(url).save(
        session_id=session_id,
        user_id=user_id,
        channel=channel,
        metadata=metadata,
        created_at=from_epoch_seconds(created_at),
        updated_at=from_epoch_seconds(created_at),
    )


def _fail(service: OnboardingService, *times: float, user_id: str = "u") -> bool:
    """Reads that began and failed at ``times``; whether the last one paused reading."""
    paused = False
    for at in times:
        paused = service.fail_read(user_id, "web", started=at, now=at, rule=_RULE)
    return paused


async def test_an_unknown_user_has_no_record(url):
    assert await OnboardingService(url).get("u", "web") is None


async def test_claiming_the_prompt_is_first_writer_wins(url):
    service = OnboardingService(url)

    assert await service.claim_prompt("u", "web", "web:u:a", now=10.0) is True
    assert await service.claim_prompt("u", "web", "web:u:b", now=11.0) is False

    record = await service.get("u", "web")
    assert record is not None
    assert (record.asked_session_id, record.asked_at, record.completed_at) == ("web:u:a", 10.0, None)


async def test_completing_records_when_and_keeps_the_asking_session(url):
    service = OnboardingService(url)
    await service.claim_prompt("u", "web", "web:u", now=10.0)

    await service.complete("u", "web", now=20.0)

    record = await service.get("u", "web")
    assert record is not None
    assert (record.asked_session_id, record.asked_at, record.completed_at) == ("web:u", 10.0, 20.0)


async def test_only_the_first_completion_wins(url):
    """Two turns completing at once: one is told it won, and the time is its."""
    service = OnboardingService(url)
    await service.claim_prompt("u", "web", "web:u", now=10.0)
    assert await service.complete("u", "web", now=20.0) is True

    assert await service.complete("u", "web", now=30.0) is False

    record = await service.get("u", "web")
    assert record is not None
    assert record.completed_at == 20.0


async def test_an_empty_reply_counts_and_the_second_closes(url):
    service = OnboardingService(url)
    await service.claim_prompt("u", "web", "web:u", now=10.0)

    assert await service.record_empty_reply("u", "web", max_empty=2, now=20.0) is False
    record = await onboarding_row(url, "u", "web")
    assert record is not None
    assert (record.attempts, record.completed_at) == (1, None)

    assert await service.record_empty_reply("u", "web", max_empty=2, now=30.0) is True
    record = await onboarding_row(url, "u", "web")
    assert record is not None
    assert (record.attempts, record.completed_at) == (2, 30.0)


async def test_a_real_answer_can_win_after_an_empty_reply_closes_the_gate(url):
    """A concurrent real answer must not be lost when an empty reply wins first."""
    service = OnboardingService(url)
    await service.claim_prompt("u", "web", "web:u", now=10.0)

    assert await service.record_empty_reply("u", "web", max_empty=2, now=20.0) is False
    assert await service.record_empty_reply("u", "web", max_empty=2, now=30.0) is True

    assert await service.complete("u", "web", now=35.0) is False
    assert await service.complete_answer("u", "web", now=40.0) is True
    record = await onboarding_row(url, "u", "web")
    assert record is not None
    assert (record.attempts, record.completed_at) == (2, 40.0)
    assert await service.complete_answer("u", "web", now=50.0) is False


async def test_an_answer_can_take_over_an_expiry(url):
    """Expiry follows a read that found no answer; a concurrent message's
    answer still wins over it."""
    service = OnboardingService(url)
    await service.claim_prompt("u", "web", "web:u", now=10.0)
    assert await service.complete("u", "web", now=20.0) is True

    assert await service.complete_answer("u", "web", now=30.0) is True

    record = await service.get("u", "web")
    assert record is not None
    assert (record.completed_at, record.closed_by) == (30.0, "answer")


@pytest.mark.parametrize("first", ["answer", "expired"])
async def test_nothing_takes_over_an_answer(url, first):
    service = OnboardingService(url)
    await service.claim_prompt("u", "web", "web:u", now=10.0)
    await service.record_empty_reply("u", "web", max_empty=2, now=15.0)
    assert await service.complete_answer("u", "web", now=20.0) is True

    takeover = service.complete_answer if first == "answer" else service.complete
    assert await takeover("u", "web", now=30.0) is False

    record = await onboarding_row(url, "u", "web")
    assert record is not None
    assert (record.attempts, record.completed_at, record.closed_by) == (1, 20.0, "answer")


async def test_an_empty_reply_without_a_row_inserts_one(url):
    """A user asked before the table existed: an empty reply is counted too,
    and the row's answer window starts then."""
    service = OnboardingService(url)

    assert await service.record_empty_reply("u", "web", max_empty=2, now=20.0) is False

    record = await onboarding_row(url, "u", "web")
    assert record is not None
    assert (record.asked_session_id, record.asked_at, record.attempts, record.completed_at) == (None, 20.0, 1, None)


async def test_an_empty_reply_starts_the_window_of_a_row_without_one(url):
    """A row stored before `asked_at` was set on insert gets one on its next
    empty reply, so its answer window can run out too."""
    service = OnboardingService(url)
    async with get_engine(url).begin() as conn:
        await conn.execute(
            Onboarding.__table__.insert().values(user_id="u", channel="web", attempts=0)  # type: ignore[attr-defined]
        )

    await service.record_empty_reply("u", "web", max_empty=3, now=20.0)

    record = await onboarding_row(url, "u", "web")
    assert record is not None
    assert (record.asked_at, record.attempts) == (20.0, 1)


async def test_failed_late_reads_close_the_gate_as_expired(url):
    service = OnboardingService(url)
    await service.claim_prompt("u", "web", "web:u", now=10.0)

    assert await service.record_failed_late_read("u", "web", max_reads=2, now=20.0) is False
    assert await service.record_failed_late_read("u", "web", max_reads=2, now=30.0) is True

    record = await onboarding_row(url, "u", "web")
    assert record is not None
    assert (record.attempts, record.completed_at, record.closed_by) == (2, 30.0, "expired")
    assert await service.complete_answer("u", "web", now=40.0) is True


async def test_a_later_empty_reply_keeps_the_start_time(url):
    service = OnboardingService(url)
    await service.claim_prompt("u", "web", "web:u", now=10.0)

    await service.record_empty_reply("u", "web", max_empty=3, now=20.0)

    record = await onboarding_row(url, "u", "web")
    assert record is not None
    assert (record.asked_at, record.attempts) == (10.0, 1)


async def test_completing_without_a_row_inserts_one(url):
    """A user asked before the table existed: the reply still closes the gate."""
    service = OnboardingService(url)

    assert await service.complete("u", "web", now=20.0) is True

    record = await service.get("u", "web")
    assert record is not None
    assert (record.asked_session_id, record.completed_at) == (None, 20.0)


@pytest.mark.parametrize("reason", ["legacy", "existing"])
async def test_closing_a_known_user_creates_a_completed_row(url, reason):
    """A user who will never be asked gets a completed row, and why."""
    service = OnboardingService(url)

    assert await service.complete_known("u", "web", now=20.0, reason=reason) is True

    record = await onboarding_row(url, "u", "web")
    assert record is not None
    assert (record.asked_session_id, record.asked_at, record.completed_at, record.attempts) == (None, None, 20.0, 0)
    assert record.closed_by == reason


async def test_closing_a_known_user_leaves_an_open_row_as_it_is(url):
    service = OnboardingService(url)
    await service.claim_prompt("u", "web", "web:u", now=10.0)

    assert await service.complete_known("u", "web", now=20.0, reason="existing") is False

    record = await service.get("u", "web")
    assert record is not None
    assert (record.asked_session_id, record.asked_at, record.completed_at) == ("web:u", 10.0, None)


@pytest.mark.parametrize("closed_by", ["answer", "expired", "empty"])
async def test_closing_a_known_user_leaves_a_closed_row_as_it_is(url, closed_by):
    service = OnboardingService(url)
    if closed_by == "empty":
        await service.record_empty_reply("u", "web", max_empty=1, now=10.0)
    elif closed_by == "answer":
        await service.complete_answer("u", "web", now=10.0)
    else:
        await service.complete("u", "web", now=10.0)

    assert await service.complete_known("u", "web", now=20.0, reason="legacy") is False

    record = await service.get("u", "web")
    assert record is not None
    assert (record.completed_at, record.closed_by) == (10.0, closed_by)


async def test_closing_a_known_user_fills_the_completed_cache(url):
    service = OnboardingService(url)
    assert service.is_completed_cached("u", "web") is False

    await service.complete_known("u", "web", now=20.0, reason="existing")

    assert service.is_completed_cached("u", "web") is True


async def test_the_record_is_per_user_and_channel(url):
    service = OnboardingService(url)
    await service.claim_prompt("u", "slack-thread-1", "slack-thread-1:u", now=10.0)

    assert await service.get("u", "slack-thread-2") is None
    assert await service.get("v", "slack-thread-1") is None


async def test_stored_sessions_count_conversations_for_that_user_and_channel_only(url):
    service = SessionService(url)
    assert await service.has_any("u", "web") is False

    await _store_session(url, f"web:u:{_CONVERSATION}", user_id="u")
    await _store_session(url, "telegram:u", user_id="u", channel="telegram")
    await _store_session(url, "web:v", user_id="v")

    assert await service.has_any("u", "web") is True
    assert await service.has_any("u", "slack") is False
    assert await service.has_any("w", "web") is False


async def test_stored_sessions_leave_out_memory_free_conversations(url):
    service = SessionService(url)
    await _store_session(url, f"web:u:{_CONVERSATION}", user_id="u", metadata='{"memory_free": "true"}')
    await _store_session(url, "web:v", user_id="v", metadata='{"onboarding_complete": "true"}')
    await _store_session(url, "web:w", user_id="w", metadata="")

    assert await service.has_any("u", "web") is False
    assert await service.has_any("v", "web") is True
    assert await service.has_any("w", "web") is True


async def test_stored_sessions_created_before_count_only_older_ones(url):
    await _store_session(url, "web:u", user_id="u", created_at=10.0)
    await _store_session(url, f"web:v:{_CONVERSATION}", user_id="v", created_at=5.0, metadata='{"memory_free": "true"}')

    async with session_scope(url) as session:
        repo = SessionRepository(session)
        assert await repo.exists_for("u", "web", created_before=from_epoch_seconds(10.5)) is True
        assert await repo.exists_for("u", "web", created_before=from_epoch_seconds(10.0)) is False
        assert await repo.exists_for("u", "web", created_before=None) is True
        assert (
            await repo.exists_for("v", "web", created_before=from_epoch_seconds(10.0)) is False
        )  # memory-free, however old


async def test_renaming_moves_onboarding_and_its_asking_session(url):
    identities = IdentityService(url)
    await identities.create_identity("usr_hash", channel="web", channel_user_id="123")
    onboarding = OnboardingService(url)
    await onboarding.claim_prompt("usr_hash", "web", f"web:usr_hash:{_CONVERSATION}", now=10.0)

    await identities.rename_identity("usr_hash", "alice")

    assert await onboarding.get("usr_hash", "web") is None
    record = await onboarding.get("alice", "web")
    assert record is not None
    assert record.asked_session_id == f"web:alice:{_CONVERSATION}"


@pytest.mark.parametrize(
    ("asked", "moved"),
    [
        (f"web:e:{_CONVERSATION}", f"web:alice:{_CONVERSATION}"),
        ("web:e", "web:alice"),
        ("slack-thread-e:e", "slack-thread-e:alice"),
    ],
)
async def test_renaming_rekeys_the_asking_session_like_the_session_itself(url, asked, moved):
    """The id is replaced as a whole segment, as the session's own key is."""
    identities = IdentityService(url)
    await identities.create_identity("e", channel="web", channel_user_id="123")
    onboarding = OnboardingService(url)
    await onboarding.claim_prompt("e", "web", asked, now=10.0)

    await identities.rename_identity("e", "alice")

    record = await onboarding.get("alice", "web")
    assert record is not None
    assert record.asked_session_id == moved


async def test_merging_keeps_the_source_s_completed_onboarding(url):
    """The source answered, the target was only asked: the answer survives."""
    identities = IdentityService(url)
    await identities.create_identity("usr_hash", channel="web", channel_user_id="123")
    await identities.create_identity("alice", channel="telegram", channel_user_id="456")
    onboarding = OnboardingService(url)
    await onboarding.claim_prompt("usr_hash", "web", "web:usr_hash", now=10.0)
    await onboarding.complete("usr_hash", "web", now=11.0)
    await onboarding.claim_prompt("alice", "web", "web:alice", now=5.0)

    await identities.rename_identity("usr_hash", "alice")

    record = await onboarding.get("alice", "web")
    assert record is not None
    assert (record.asked_session_id, record.completed_at) == ("web:alice", 11.0)
    assert await onboarding.get("usr_hash", "web") is None


async def test_a_completed_pair_is_cached_and_forgotten_on_rename(url, monkeypatch):
    identities = IdentityService(url)
    await identities.create_identity("usr_hash", channel="web", channel_user_id="123")
    onboarding = OnboardingService(url)
    await onboarding.claim_prompt("usr_hash", "web", "web:usr_hash", now=10.0)
    assert onboarding.is_completed_cached("usr_hash", "web") is False

    await onboarding.complete("usr_hash", "web", now=11.0)

    assert onboarding.is_completed_cached("usr_hash", "web") is True
    await identities.rename_identity("usr_hash", "alice")
    assert onboarding.is_completed_cached("usr_hash", "web") is False
    assert onboarding.is_completed_cached("alice", "web") is False
    assert (await onboarding.get("alice", "web")).completed_at == 11.0  # type: ignore[union-attr]
    assert onboarding.is_completed_cached("alice", "web") is True


async def test_the_completed_cache_is_bounded(url, monkeypatch):
    monkeypatch.setattr(onboarding_module, "_COMPLETED_CACHE_SIZE", 2)
    onboarding = OnboardingService(url)
    for user in ("a", "b", "c"):
        await onboarding.complete(user, "web", now=1.0)

    assert [onboarding.is_completed_cached(user, "web") for user in ("a", "b", "c")] == [False, True, True]


async def test_merging_keeps_the_target_s_onboarding(url):
    identities = IdentityService(url)
    await identities.create_identity("usr_hash", channel="web", channel_user_id="123")
    await identities.create_identity("alice", channel="telegram", channel_user_id="456")
    onboarding = OnboardingService(url)
    await onboarding.claim_prompt("usr_hash", "web", "web:usr_hash", now=10.0)
    await onboarding.claim_prompt("alice", "web", "web:alice", now=5.0)
    await onboarding.complete("alice", "web", now=6.0)

    await identities.rename_identity("usr_hash", "alice")

    record = await onboarding.get("alice", "web")
    assert record is not None
    assert (record.asked_session_id, record.completed_at) == ("web:alice", 6.0)
    assert await onboarding.get("usr_hash", "web") is None


@pytest.mark.parametrize("ending", ["rename", "close"])
async def test_a_rename_or_a_closed_gate_drops_the_failed_reads(url, ending):
    service = OnboardingService(url)
    for user_id in ("u", "other"):
        _fail(service, 10.0, 11.0, 12.0, user_id=user_id)

    if ending == "rename":
        onboarding_module.forget_user(url, "u")
    else:
        await service.complete_answer("u", "web", now=20.0)

    assert service.begin_read("u", "web", now=13.0, rule=_RULE)
    assert not service.begin_read("other", "web", now=13.0, rule=_RULE)


def test_failures_far_apart_do_not_pause():
    service = OnboardingService(None)
    assert not _fail(service, 0.0, 1.0)
    assert not _fail(service, 1.0 + _RULE.run_s)  # a new run
    assert service.begin_read("u", "web", now=122.0, rule=_RULE)
    assert _fail(service, 122.0, 123.0)


def test_an_old_pause_does_not_make_one_new_failure_pause():
    service = OnboardingService(None)
    assert _fail(service, 0.0, 1.0, 2.0)
    assert service.begin_read("u", "web", now=2.0 + _RULE.run_s, rule=_RULE)
    assert not _fail(service, 2.0 + _RULE.run_s)


def test_one_of_the_turns_at_once_tries_again_after_a_pause():
    service = OnboardingService(None)
    _fail(service, 0.0, 1.0, 2.0)
    assert [service.begin_read("u", "web", now=at, rule=_RULE) for at in (61.0, 62.0, 62.5, 63.0)] == [
        False,
        True,
        False,
        False,
    ]
    # Its failure pauses again, from when it failed
    assert service.fail_read("u", "web", started=62.0, now=90.0, rule=_RULE)
    assert not service.begin_read("u", "web", now=149.0, rule=_RULE)
    # and its success ends the run
    assert service.begin_read("u", "web", now=150.0, rule=_RULE)
    service.pass_read("u", "web", started=150.0)
    assert service.begin_read("u", "web", now=151.0, rule=_RULE)
    assert service.begin_read("u", "web", now=151.0, rule=_RULE)


def test_a_retry_still_running_holds_back_no_read_once_the_run_is_old():
    service = OnboardingService(None)
    _fail(service, 0.0, 1.0, 2.0)
    run_ends = 2.0 + _RULE.run_s
    assert service.begin_read("u", "web", now=run_ends - 10.0, rule=_RULE)  # the retry, which never ends
    assert not service.begin_read("u", "web", now=run_ends - 1.0, rule=_RULE)

    assert [service.begin_read("u", "web", now=run_ends + at, rule=_RULE) for at in (0.0, 1.0)] == [True, True]


def test_a_read_begun_before_the_failures_does_not_end_their_run():
    service = OnboardingService(None)
    _fail(service, 1.0, 2.0, 3.0)
    service.pass_read("u", "web", started=0.0)
    assert not service.begin_read("u", "web", now=4.0, rule=_RULE)


def test_the_failed_reads_are_bounded(monkeypatch):
    monkeypatch.setattr(onboarding_module, "_FAILED_READS_SIZE", 2)
    service = OnboardingService(None)
    for user_id in ("a", "b", "c"):
        _fail(service, 0.0, 1.0, 2.0, user_id=user_id)
    assert [service.begin_read(u, "web", now=3.0, rule=_RULE) for u in ("a", "b", "c")] == [True, False, False]
