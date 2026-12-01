"""Call threads and their members: `call_threads`, `call_thread_members`.

A member row is the durable record that a call belonged to a thread: it
outlives the call itself, so a purged call still shows in its thread as a stub
(sid, date, outcome) with no transcript.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy import func, update
from sqlmodel import col, select

from pincer.db.dialect import dialect_of, upsert
from pincer.db.ids import is_id
from pincer.models.identity import profile_id_of
from pincer.models.voice import CallThread, CallThreadMember, VoiceCall
from pincer.repositories.base import BaseRepository

if TYPE_CHECKING:
    from collections.abc import Sequence


class ThreadRepository(BaseRepository[CallThread, str]):
    model = CallThread

    async def set_fields(self, thread_id: str, values: dict[str, Any]) -> int:
        """An id that could never exist changes nothing, quietly — as `BaseRepository.get`."""
        if not is_id(thread_id):
            return 0
        stmt = update(CallThread).where(col(CallThread.id) == thread_id).values(**values)
        return int((await self.session.exec(stmt)).rowcount)

    async def claim_owner(self, thread_id: str, owner_user_id: str) -> int:
        """Set the owner of a thread that has none; an owned thread keeps its owner."""
        if not is_id(thread_id) or not owner_user_id:
            return 0
        stmt = (
            update(CallThread)
            .where(col(CallThread.id) == thread_id, col(CallThread.owner_user_id) == "")
            .values(owner_user_id=owner_user_id, profile_id=profile_id_of(owner_user_id))
        )
        return int((await self.session.exec(stmt)).rowcount)

    async def for_number(
        self, primary_number: str, status: str, updated_since: str, limit: int
    ) -> Sequence[CallThread]:
        """Threads for a number in a status, most recently active first.

        More than one is the caller's problem to refuse: an ambiguous match
        must not be guessed at.
        """
        stmt = (
            select(CallThread)
            .where(
                col(CallThread.primary_number) == primary_number,
                col(CallThread.status) == status,
                col(CallThread.updated_at) >= updated_since,
            )
            .order_by(col(CallThread.updated_at).desc())
            .limit(limit)
        )
        return (await self.session.exec(stmt)).all()

    async def stale_ids(self, status: str, older_than: str) -> Sequence[str]:
        stmt = select(CallThread.id).where(col(CallThread.status) != status, col(CallThread.updated_at) < older_than)
        return (await self.session.exec(stmt)).all()

    async def search(
        self,
        *,
        statuses: Sequence[str] = (),
        query: str = "",
        limit: int,
        offset: int = 0,
    ) -> Sequence[CallThread]:
        """Threads by most recent activity, newest first."""
        stmt = select(CallThread)
        if statuses:
            stmt = stmt.where(col(CallThread.status).in_(list(statuses)))
        if query:
            like = f"%{query}%"
            stmt = stmt.where(
                col(CallThread.subject).like(like)
                | col(CallThread.contact_name).like(like)
                | col(CallThread.primary_number).like(like)
            )
        stmt = stmt.order_by(col(CallThread.updated_at).desc()).limit(limit).offset(offset)
        return (await self.session.exec(stmt)).all()


class ThreadMemberRepository(BaseRepository[CallThreadMember, str]):
    model = CallThreadMember

    async def for_call(self, call_sid: str) -> CallThreadMember | None:
        stmt = select(CallThreadMember).where(col(CallThreadMember.call_sid) == call_sid)
        return (await self.session.exec(stmt)).first()

    async def attach(self, values: dict[str, Any]) -> None:
        """Attach a call to a thread; re-attaching moves it.

        A re-attach also fills in the call's date and direction when it now
        knows them (the call may have had no row at its first attach), but
        never blanks what the member row already holds.
        """
        await self.session.exec(
            upsert(
                dialect_of(self.session),
                CallThreadMember,
                values,
                index_elements=["call_sid"],
                set_=lambda excluded: {
                    "thread_id": excluded.thread_id,
                    "attach_kind": excluded.attach_kind,
                    "attached_at": excluded.attached_at,
                    "call_started_at": func.coalesce(excluded.call_started_at, CallThreadMember.call_started_at),
                    "direction": func.coalesce(func.nullif(excluded.direction, ""), CallThreadMember.direction),
                },
            )
        )

    async def detach(self, call_sid: str) -> int:
        return await self.delete_where(col(CallThreadMember.call_sid) == call_sid)

    async def backfill_call_facts(
        self, call_sid: str, *, call_started_at: str | None = None, direction: str | None = None
    ) -> int:
        """Copy the call's date and direction onto its member row, which
        survives the call. A fact passed as None or "" is left as stored."""
        facts = {
            name: value for name, value in (("call_started_at", call_started_at), ("direction", direction)) if value
        }
        if not facts:
            return 0
        stmt = update(CallThreadMember).where(col(CallThreadMember.call_sid) == call_sid).values(**facts)
        return int((await self.session.exec(stmt)).rowcount)

    async def set_outcome(self, call_sid: str, *, outcome_code: str, task_result: str) -> int:
        stmt = (
            update(CallThreadMember)
            .where(col(CallThreadMember.call_sid) == call_sid)
            .values(outcome_code=outcome_code, task_result=task_result)
        )
        return int((await self.session.exec(stmt)).rowcount)

    async def with_calls(self, thread_id: str) -> Sequence[tuple[CallThreadMember, VoiceCall | None]]:
        """A thread's members, each with its call row when the call still exists.

        A member whose call has been purged comes back with `None` rather than
        being dropped: the thread keeps a stub for it (§5).

        Ordered by when the call happened, falling back to when it was
        attached, with `call_sid` breaking ties (SQLite's `rowid` has no
        Postgres equivalent). Sorted here rather than in SQL: the fallback
        needs an empty-string check, and `call_started_at` is `TEXT` on SQLite
        but `TIMESTAMP` on Postgres, where comparing it to `''` is an error.
        """
        if not is_id(thread_id):
            return []
        stmt = (
            select(CallThreadMember, VoiceCall)
            .outerjoin(VoiceCall, col(VoiceCall.call_sid) == col(CallThreadMember.call_sid))
            .where(col(CallThreadMember.thread_id) == thread_id)
        )
        rows = [(member, call) for member, call in (await self.session.exec(stmt)).all()]
        return sorted(rows, key=lambda pair: (pair[0].call_started_at or pair[0].attached_at or "", pair[0].call_sid))

    async def move_thread(self, from_thread_id: str, to_thread_id: str, *, attach_kind: str, attached_at: str) -> int:
        stmt = (
            update(CallThreadMember)
            .where(col(CallThreadMember.thread_id) == from_thread_id)
            .values(thread_id=to_thread_id, attach_kind=attach_kind, attached_at=attached_at)
        )
        return int((await self.session.exec(stmt)).rowcount)
