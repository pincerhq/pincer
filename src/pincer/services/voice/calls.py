"""Call rows, transcripts and actions."""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, Any

from fastapi import Depends

from pincer.db.session import session_scope
from pincer.models.voice import CallAction, CallTranscript
from pincer.repositories.voice import (
    CallActionRepository,
    CallOriginRepository,
    CallRepository,
    ThreadMemberRepository,
    TranscriptRepository,
)
from pincer.services.base import DatabaseService

if TYPE_CHECKING:
    from collections.abc import Sequence

    from sqlmodel.ext.asyncio.session import AsyncSession


async def _sync_thread(session: AsyncSession, values: dict[str, Any]) -> None:
    """Match the call row and its `call_thread_members` row (see `CallsService.save_call`)."""
    members = ThreadMemberRepository(session)
    call_sid = str(values["call_sid"])
    membership = await members.for_call(call_sid)
    await CallRepository(session).set_fields(
        call_sid,
        {
            "thread_id": membership.thread_id if membership else "",
            "thread_attach_kind": membership.attach_kind if membership else "",
        },
    )
    if membership is not None:
        await members.backfill_call_facts(
            call_sid,
            call_started_at=values.get("started_at"),
            direction=values.get("direction"),
        )


class CallsService(DatabaseService):
    async def save_call(self, values: dict[str, Any], *, thread_columns_from_members: bool = False) -> None:
        """Write the call row.

        With `thread_columns_from_members`, the thread columns are re-derived
        from `call_thread_members` afterwards — the durable membership record —
        and the member row's start date and direction are backfilled from this
        call, so a purged call still shows a date in its thread.
        """
        async with session_scope(self._url) as session:
            await CallRepository(session).save(values)
            if thread_columns_from_members:
                await _sync_thread(session, values)

    async def add_ended_call(self, values: dict[str, Any]) -> None:
        """The whole row of a call that ended without one. A row that already
        exists (written at the answer) keeps its facts. Either way the thread
        columns are synced as in `save_call`, from the facts that are stored."""
        async with session_scope(self._url) as session:
            calls = CallRepository(session)
            facts = values
            if not await calls.insert_if_absent(values):
                stored = await calls.by_sid(str(values["call_sid"]))
                if stored is not None:
                    facts = _as_dict(stored)
            await _sync_thread(session, facts)

    async def record_call_start(self, values: dict[str, Any]) -> None:
        """The row of a call that just started. A row that already exists (the
        call re-registered after its state was lost) keeps its start."""
        async with session_scope(self._url) as session:
            await CallRepository(session).insert_if_absent(values)

    async def record_call_end(self, values: dict[str, Any]) -> None:
        """Close the call's row: only `ended_at` and `failure_code` change.
        Without a row (its start write failed), the whole row is written."""
        async with session_scope(self._url) as session:
            calls = CallRepository(session)
            closed = await calls.set_fields(
                str(values["call_sid"]), {"ended_at": values["ended_at"], "failure_code": values["failure_code"]}
            )
            if not closed:
                await calls.save(values)

    async def close_open_calls(self, failure_code: str) -> int:
        """End the rows of calls a previous process never tore down."""
        async with session_scope(self._url) as session:
            return await CallRepository(session).close_open(failure_code)

    async def set_fields(self, call_sid: str, values: dict[str, Any]) -> int:
        async with session_scope(self._url) as session:
            return await CallRepository(session).set_fields(call_sid, values)

    async def get(self, call_sid: str) -> dict[str, Any] | None:
        async with session_scope(self._url) as session:
            row = await CallRepository(session).by_sid(call_sid)
        return None if row is None else _as_dict(row)

    async def add_transcript_lines(self, rows: Sequence[dict[str, Any]]) -> None:
        if not rows:
            return
        async with session_scope(self._url) as session:
            await TranscriptRepository(session).add_many([CallTranscript(**row) for row in rows])

    async def add_actions(self, rows: Sequence[dict[str, Any]]) -> None:
        if not rows:
            return
        async with session_scope(self._url) as session:
            await CallActionRepository(session).add_many([CallAction(**row) for row in rows])

    async def transcript_for(
        self, call_id: str, *, limit: int | None = None, final_only: bool = False
    ) -> list[dict[str, Any]]:
        async with session_scope(self._url) as session:
            rows = await TranscriptRepository(session).for_call(call_id, limit=limit, final_only=final_only)
        return [_as_dict(row) for row in rows]

    async def page_with_thread(
        self,
        *,
        direction: str | None = None,
        completed: bool | None = None,
        thread_id: str | None = None,
        limit: int,
        offset: int,
    ) -> list[dict[str, Any]]:
        """A page of calls, each with its thread's subject as `thread_subject`."""
        async with session_scope(self._url) as session:
            rows = await CallRepository(session).page_with_thread(
                direction=direction, completed=completed, thread_id=thread_id, limit=limit, offset=offset
            )
        return [{**_as_dict(call), "thread_subject": subject} for call, subject in rows]

    async def get_with_thread(self, call_sid: str) -> dict[str, Any] | None:
        async with session_scope(self._url) as session:
            found = await CallRepository(session).with_thread(call_sid)
        if found is None:
            return None
        call, subject = found
        return {**_as_dict(call), "thread_subject": subject}

    async def detail(self, call_sid: str) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]] | None:
        """The call with its thread subject, final transcript and actions — one read, one snapshot."""
        async with session_scope(self._url) as session:
            found = await CallRepository(session).with_thread(call_sid)
            if found is None:
                return None
            transcript = await TranscriptRepository(session).for_call(call_sid, final_only=True)
            actions = await CallActionRepository(session).for_call(call_sid)
        call, subject = found
        return (
            {**_as_dict(call), "thread_subject": subject},
            [_as_dict(row) for row in transcript],
            [_as_dict(row) for row in actions],
        )

    async def terminated_between(
        self,
        start: str,
        end: str | None = None,
        *,
        language: str | None = None,
        only_failures: bool = False,
        failure_code: str | None = None,
    ) -> list[dict[str, Any]]:
        """Calls that ended, newest first — what every report reads."""
        async with session_scope(self._url) as session:
            rows = await CallRepository(session).terminated_between(
                start, end, language=language, only_failures=only_failures, failure_code=failure_code
            )
        return [_as_dict(row) for row in rows]

    async def started_since(self, cutoff: str, *, failure_code: str | None = None) -> list[dict[str, Any]]:
        async with session_scope(self._url) as session:
            rows = await CallRepository(session).started_since(cutoff, failure_code=failure_code)
        return [_as_dict(row) for row in rows]

    async def count_since(self, cutoff: str, *, failure_code: str | None = None) -> int:
        async with session_scope(self._url) as session:
            return await CallRepository(session).count_since(cutoff, failure_code=failure_code)

    async def report_delivery_since(self, cutoff: str) -> list[tuple[str | None, str | None]]:
        async with session_scope(self._url) as session:
            return list(await CallRepository(session).reported_since(cutoff))

    async def newest_for_user(self, pincer_user_id: str) -> dict[str, Any] | None:
        async with session_scope(self._url) as session:
            rows = await CallRepository(session).newest_for_user(pincer_user_id)
        return _as_dict(rows[0]) if rows else None

    async def get_for_user(self, call_sid: str, pincer_user_id: str) -> dict[str, Any] | None:
        async with session_scope(self._url) as session:
            row = await CallRepository(session).owned_by(call_sid, pincer_user_id)
        return None if row is None else _as_dict(row)

    async def actions_for(self, call_id: str) -> list[dict[str, Any]]:
        async with session_scope(self._url) as session:
            rows = await CallActionRepository(session).for_call(call_id)
        return [_as_dict(row) for row in rows]

    # ── Call origins (issue #303) ─────────────────────────

    async def save_call_origin(self, values: dict[str, Any]) -> None:
        """Record who asked for an outbound call, where, and in which chat."""
        async with session_scope(self._url) as session:
            await CallOriginRepository(session).save(values)

    async def complete_call_report(
        self, call_sid: str, outcome: str, text: str, reported_at: str, redial_at: str | None = None
    ) -> bool:
        """Store the call's final report, once.

        Args:
            call_sid: The call.
            outcome: The short outcome code.
            text: The report as sent.
            reported_at: Now, ISO.
            redial_at: When the call is dialled again, ISO; None keeps what `set_redial_at` stored.

        Returns:
            False when it was already reported (or the call has no origin row): the report must not go
            out twice.
        """
        async with session_scope(self._url) as session:
            return await CallOriginRepository(session).complete(call_sid, outcome, text, reported_at, redial_at) > 0

    async def set_redial_at(self, call_sid: str, redial_at: str) -> None:
        """Store when the call is dialled again (ISO), whether or not its report is written yet."""
        async with session_scope(self._url) as session:
            await CallOriginRepository(session).set_redial_at(call_sid, redial_at)

    async def get_call_origin(self, call_sid: str) -> dict[str, Any] | None:
        async with session_scope(self._url) as session:
            row = await CallOriginRepository(session).get_by(call_sid=call_sid)
        return None if row is None else _as_dict(row)

    async def list_unreported_since(self, cutoff: str) -> list[dict[str, Any]]:
        """Calls placed since `cutoff` whose final report never went out."""
        async with session_scope(self._url) as session:
            rows = await CallOriginRepository(session).unreported_since(cutoff)
        return [_as_dict(row) for row in rows]

    async def list_call_reports(
        self, pincer_user_id: str, session_key: str, since: str | None = None
    ) -> list[dict[str, Any]]:
        """The final reports of the calls one chat session asked for, oldest first."""
        async with session_scope(self._url) as session:
            rows = await CallOriginRepository(session).reports_for_session(pincer_user_id, session_key, since)
        return [_as_dict(row) for row in rows]


def _as_dict(row: Any) -> dict[str, Any]:
    return {name: getattr(row, name) for name in row.__class__.model_fields}


async def get_calls_service() -> CallsService:
    """FastAPI dependency: calls, transcripts and actions on the configured database."""
    from pincer.config import get_settings_relaxed

    return await CallsService.for_path(get_settings_relaxed().db_path)


CallsServiceDep = Annotated[CallsService, Depends(get_calls_service)]
