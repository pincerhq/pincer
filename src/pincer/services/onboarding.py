"""Onboarding state: whether a user on a channel was asked, where, and whether they answered."""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from pincer.db.session import session_scope
from pincer.repositories.onboarding import OnboardingRepository
from pincer.services.base import DatabaseService

if TYPE_CHECKING:
    from pincer.models.onboarding import ClosedBy

# (database url, user id, channel) pairs known to be done with onboarding, so
# their turns read nothing. Done is final, short of a rename (`forget_user`).
_COMPLETED_CACHE_SIZE = 4096
# Pairs whose reads are failing (`_failed_reads`).
_FAILED_READS_SIZE = 4096

_completed: OrderedDict[tuple[str | None, str, str], None] = OrderedDict()


@dataclass(frozen=True, slots=True)
class FailedReadsRule:
    """When failed reads of a user's messages pause reading, in seconds."""

    max_failures: int  # this many in a row pause it
    pause_s: float  # for this long after the last one
    run_s: float  # a failure this old is no longer part of the run; longer than `pause_s`


@dataclass(slots=True)
class _FailedReads:
    """A run of failed reads; times are monotonic."""

    failures: int = 0
    failed_at: float = 0.0
    retried_at: float | None = None  # when the read trying again after a pause began, while it runs


# Process-wide and never stored: a restart or another process only costs a few
# more failing calls.
_failed_reads: OrderedDict[tuple[str | None, str, str], _FailedReads] = OrderedDict()


def _remember_completed(url: str | None, user_id: str, channel: str) -> None:
    _failed_reads.pop((url, user_id, channel), None)
    _completed[(url, user_id, channel)] = None
    _completed.move_to_end((url, user_id, channel))
    while len(_completed) > _COMPLETED_CACHE_SIZE:
        _completed.popitem(last=False)


def forget_user(url: str | None, user_id: str) -> None:
    """Drop a user's cached pairs and failed reads (an identity rename moves or merges their rows).

    Only this process's cache: a rename made by another process reaches it
    when that process restarts.
    """
    for key in [key for key in _completed if key[0] == url and key[1] == user_id]:
        del _completed[key]
    for key in [key for key in _failed_reads if key[0] == url and key[1] == user_id]:
        del _failed_reads[key]


def _reset_for_tests() -> None:
    _completed.clear()
    _failed_reads.clear()


@dataclass(frozen=True, slots=True)
class OnboardingRecord:
    asked_session_id: str | None
    asked_at: float | None
    completed_at: float | None
    attempts: int
    closed_by: ClosedBy | None


class OnboardingService(DatabaseService):
    def is_completed_cached(self, user_id: str, channel: str) -> bool:
        """True when this process already knows the user is done; no read."""
        key = (self._url, user_id, channel)
        if key not in _completed:
            return False
        _completed.move_to_end(key)
        return True

    def begin_read(self, user_id: str, channel: str, *, now: float, rule: FailedReadsRule) -> bool:
        """Whether a message may be read now, at monotonic time `now`; False while reads are paused.

        Once the pause is over, the first caller gets the one read that tries
        again, and the others stay paused until it ends. Pass the same `now` as
        `started` to the method that ends the read.
        """
        run = _failed_reads.get((self._url, user_id, channel))
        if run is None or run.failures < rule.max_failures or now - run.failed_at >= rule.run_s:
            return True
        if now - (run.failed_at if run.retried_at is None else run.retried_at) < rule.pause_s:
            return False
        run.retried_at = now
        return True

    def fail_read(self, user_id: str, channel: str, *, started: float, now: float, rule: FailedReadsRule) -> bool:
        """Count a read whose extraction call failed; True when reads are now
        paused. A read begun `run_s` or more after the last failure starts a new run."""
        key = (self._url, user_id, channel)
        run = _failed_reads.get(key)
        if run is None or started - run.failed_at >= rule.run_s:
            run = _failed_reads[key] = _FailedReads()
        run.failures += 1
        run.failed_at = now
        run.retried_at = None
        _failed_reads.move_to_end(key)
        while len(_failed_reads) > _FAILED_READS_SIZE:
            _failed_reads.popitem(last=False)
        return run.failures >= rule.max_failures

    def pass_read(self, user_id: str, channel: str, *, started: float) -> None:
        """An extraction call went through: the run of failures is over, unless
        one of them came after this read began."""
        key = (self._url, user_id, channel)
        run = _failed_reads.get(key)
        if run is not None and run.failed_at <= started:
            del _failed_reads[key]

    def abandon_read(self, user_id: str, channel: str, *, started: float) -> None:
        """A read ended with nothing learned: if it was the one trying again
        after a pause, the next message may."""
        run = _failed_reads.get((self._url, user_id, channel))
        if run is not None and run.retried_at == started:
            run.retried_at = None

    async def get(self, user_id: str, channel: str) -> OnboardingRecord | None:
        async with session_scope(self._url) as session:
            row = await OnboardingRepository(session).get_by(user_id=user_id, channel=channel)
            if row is None:
                return None
            if row.completed_at is not None:
                _remember_completed(self._url, user_id, channel)
            return OnboardingRecord(row.asked_session_id, row.asked_at, row.completed_at, row.attempts, row.closed_by)

    async def claim_prompt(self, user_id: str, channel: str, session_id: str, *, now: float) -> bool:
        """Record that `session_id` asked the question. False when another turn
        already did."""
        async with session_scope(self._url) as session:
            return await OnboardingRepository(session).insert_if_absent(
                {"user_id": user_id, "channel": channel, "asked_session_id": session_id, "asked_at": now}
            )

    async def release_prompt(self, user_id: str, channel: str, session_id: str) -> bool:
        """Undo `claim_prompt` for a turn whose reply was never saved. Leaves
        the row alone once a reply has been read against it."""
        async with session_scope(self._url) as session:
            return await OnboardingRepository(session).delete_unread_claim(user_id, channel, session_id)

    async def complete(self, user_id: str, channel: str, *, now: float) -> bool:
        """Close an open gate as expired: the answer window passed and the
        message read after it held no answer."""
        return await self._complete(user_id, channel, now=now, reason="expired")

    async def complete_answer(self, user_id: str, channel: str, *, now: float) -> bool:
        """Claim an answer, including after an empty or expired close; an answer is final."""
        return await self._complete(user_id, channel, now=now, reason="answer")

    async def complete_known(
        self, user_id: str, channel: str, *, now: float, reason: Literal["legacy", "existing"]
    ) -> bool:
        """Close the gate for a user who will never be asked: onboarded before
        the table existed (``reason="legacy"``), or with history from before
        onboarding (``reason="existing"``). Writing the row once lets their
        later turns hit the completed cache instead of reading the table.

        Insert only: an existing row, open or closed, is left as it is, since
        an open one means another turn has just asked. False when one existed.
        """
        async with session_scope(self._url) as session:
            inserted = await OnboardingRepository(session).insert_if_absent(
                {"user_id": user_id, "channel": channel, "completed_at": now, "closed_by": reason}
            )
        if inserted:
            _remember_completed(self._url, user_id, channel)
        return inserted

    async def _complete(self, user_id: str, channel: str, *, now: float, reason: Literal["answer", "expired"]) -> bool:
        async with session_scope(self._url) as session:
            won = await OnboardingRepository(session).mark_completed(user_id, channel, now, reason=reason)
        _remember_completed(self._url, user_id, channel)
        return won

    async def record_empty_reply(self, user_id: str, channel: str, *, max_empty: int, now: float) -> bool:
        """Count a reply with no answer in it; True when that closed the gate."""
        return await self._count(user_id, channel, max_count=max_empty, now=now, reason="empty")

    async def record_failed_late_read(self, user_id: str, channel: str, *, max_reads: int, now: float) -> bool:
        """Count a read after the answer window whose extraction call failed.
        It shares `attempts` with empty replies, and the `max_reads`-th closes
        the gate as expired. True when the gate is closed afterwards."""
        return await self._count(user_id, channel, max_count=max_reads, now=now, reason="expired")

    async def _count(
        self, user_id: str, channel: str, *, max_count: int, now: float, reason: Literal["empty", "expired"]
    ) -> bool:
        async with session_scope(self._url) as session:
            closed = await OnboardingRepository(session).count_empty_reply(
                user_id, channel, max_empty=max_count, now=now, reason=reason
            )
        if closed:
            _remember_completed(self._url, user_id, channel)
        return closed
