"""Recorded chat side questions: opened (or answered) with the message, finished once with the answer."""

from collections.abc import Callable, Mapping, Sequence
from typing import ClassVar, LiteralString, final
from uuid import UUID, uuid4

from app.core.json_types import uuid_from_row
from app.dao.base import BaseDAO
from app.records.chat_side_question import ChatSideQuestionRecord, NewSideQuestion


@final
class ChatSideQuestionDAO(BaseDAO[ChatSideQuestionRecord]):
    table: ClassVar[str] = "chat_side_questions"
    columns: ClassVar[tuple[str, ...]] = (
        "id",
        "agent_id",
        "user_id",
        "session_id",
        "reply_session_id",
        "message_id",
        "answer_id",
        "question",
        "expires_at",
        "finished_at",
        "created_at",
    )
    record_factory: Callable[[Mapping[str, object]], ChatSideQuestionRecord] = ChatSideQuestionRecord.from_row

    async def open(self, new: NewSideQuestion, seconds: int) -> ChatSideQuestionRecord | None:
        """Record a question that has ``seconds`` to be answered; ``None`` while the asker has one open with the agent."""
        return await self._insert(new, "clock_timestamp() + make_interval(secs => %(seconds)s), NULL", seconds)

    async def record_answered(self, new: NewSideQuestion) -> ChatSideQuestionRecord:
        """Record a question whose answer the caller stores in the same transaction."""
        record = await self._insert(new, "clock_timestamp(), clock_timestamp()", 0)
        if record is None:
            raise RuntimeError("An answered side question conflicts with nothing")
        return record

    async def _insert(self, new: NewSideQuestion, times: LiteralString, seconds: int) -> ChatSideQuestionRecord | None:
        async with self.session() as db:
            row = await db.fetchone(
                f"""INSERT INTO chat_side_questions
                        (id, agent_id, user_id, session_id, reply_session_id, message_id, answer_id, question,
                         expires_at, finished_at)
                    VALUES (%(id)s, %(agent_id)s, %(user_id)s, %(session_id)s, %(reply_session_id)s, %(message_id)s,
                            %(answer_id)s, %(question)s, {times})
                    ON CONFLICT (agent_id, user_id) WHERE finished_at IS NULL DO NOTHING
                    RETURNING {self._select_list()}""",
                {
                    "id": new.message_id or uuid4(),
                    "agent_id": new.agent_id,
                    "user_id": new.user_id,
                    "session_id": new.session_id,
                    "reply_session_id": new.reply_session_id,
                    "message_id": new.message_id,
                    "answer_id": uuid4(),
                    "question": new.question,
                    "seconds": seconds,
                },
            )
            return self._from_row(row) if row is not None else None

    async def finish(self, question_id: UUID) -> bool:
        """End an open question in the transaction that stores its answer; ``False`` when it ended or was cleared."""
        async with self.session() as db:
            row = await db.fetchone(
                "UPDATE chat_side_questions SET finished_at = clock_timestamp() "
                "WHERE id = %(id)s AND finished_at IS NULL RETURNING id",
                {"id": question_id},
            )
            return row is not None

    async def expire(self, question_id: UUID, seconds: int = 0) -> None:
        """Hand an open question to the recovery pass, ``seconds`` from now."""
        async with self.session() as db:
            await db.execute(
                "UPDATE chat_side_questions SET expires_at = clock_timestamp() + make_interval(secs => %(seconds)s) "
                "WHERE id = %(id)s AND finished_at IS NULL",
                {"id": question_id, "seconds": seconds},
            )

    async def expired(self, limit: int) -> list[ChatSideQuestionRecord]:
        """Open questions past their time, longest first."""
        async with self.session() as db:
            rows = await db.fetchall(
                f"SELECT {self._select_list()} FROM chat_side_questions "
                "WHERE finished_at IS NULL AND expires_at <= clock_timestamp() ORDER BY expires_at LIMIT %(limit)s",
                {"limit": limit},
            )
            return [self._from_row(row) for row in rows]

    async def questions_of(self, message_ids: Sequence[UUID]) -> dict[UUID, UUID]:
        """The side question each of these chat messages belongs to, as its question or its answer.

        A question that ended without an answer in the chat is left out: a reader would wait for one.
        """
        if not message_ids:
            return {}
        async with self.session() as db:
            rows = await db.fetchall(
                "SELECT message_id AS chat_message, id FROM chat_side_questions sq WHERE message_id = ANY(%(ids)s::uuid[]) "
                "AND (finished_at IS NULL OR EXISTS (SELECT FROM chat_messages cm WHERE cm.id = sq.answer_id)) "
                "UNION ALL SELECT answer_id, id FROM chat_side_questions WHERE answer_id = ANY(%(ids)s::uuid[])",
                {"ids": list(message_ids)},
            )
            return {uuid_from_row(row["chat_message"]): uuid_from_row(row["id"]) for row in rows}


chat_side_question_dao = ChatSideQuestionDAO()
