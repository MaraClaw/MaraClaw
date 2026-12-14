"""Posting ``/goal`` replies against fakes: one row per key on each path, and the ``done`` event of a web reply."""

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from app.records.agent import AgentRecord
from app.records.chat import ChatSessionRecord
from app.records.user import UserRecord
from app.services import chat_goal_reply
from app.services.chat_goal_reply import post_reply

USER = UserRecord(id=uuid4())
AGENT = AgentRecord(id=uuid4(), name="Alex", creator_id=USER.id)
SESSION = ChatSessionRecord(id=uuid4(), agent_id=AGENT.id, user_id=USER.id)


@dataclass(slots=True)
class Fakes:
    assistant_rows: list[Mapping[str, object]] = field(default_factory=list)
    reply_sources: list[tuple[UUID, UUID, UUID, str, UUID]] = field(default_factory=list)
    inserted: bool = True


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch) -> Fakes:
    state = Fakes()

    async def create_assistant_once(**kwargs: object) -> bool:
        state.assistant_rows.append(kwargs)
        return state.inserted

    async def create_chat_reply_source(
        agent: AgentRecord, sender: UserRecord, reply_session_id: UUID, result: str, reply_id: UUID
    ) -> None:
        state.reply_sources.append((agent.id, sender.id, reply_session_id, result, reply_id))

    monkeypatch.setattr(
        chat_goal_reply, "participant_dao", SimpleNamespace(get_by_type_ref=AsyncMock(return_value=None))
    )
    monkeypatch.setattr(
        chat_goal_reply, "chat_message_dao", SimpleNamespace(create_assistant_once=create_assistant_once)
    )
    monkeypatch.setattr(chat_goal_reply, "create_chat_reply_source", create_chat_reply_source)
    monkeypatch.setattr(chat_goal_reply, "connection_ctx", _no_transaction)
    return state


class _NoTransaction:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *exc: object) -> None:
        return None


def _no_transaction() -> _NoTransaction:
    return _NoTransaction()


def _sent_events(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, dict[str, object], str | None]]:
    sent: list[tuple[str, str, dict[str, object], str | None]] = []

    async def send(agent_id: str, session_id: str, event: dict[str, object], *, user_id: str | None = None) -> int:
        sent.append((agent_id, session_id, event, user_id))
        return 1

    monkeypatch.setattr("app.api.websocket.manager", SimpleNamespace(send_to_session=send))
    return sent


async def test_a_web_reply_is_an_assistant_row_under_the_key_id_then_one_done_with_one_id_for_every_field(
    monkeypatch: pytest.MonkeyPatch, fakes: Fakes
) -> None:
    sent = _sent_events(monkeypatch)

    reply_id = await post_reply(SESSION, AGENT, USER, "Hello", "web:message-1")

    assert fakes.assistant_rows == [
        {
            "message_id": reply_id,
            "agent_id": AGENT.id,
            "user_id": USER.id,
            "conversation_id": str(SESSION.id),
            "content": "Hello",
            "participant_id": None,
        }
    ]
    assert len(sent) == 1
    agent_id, session_id, event, user_id = sent[0]
    assert (agent_id, session_id, user_id) == (str(AGENT.id), str(SESSION.id), str(USER.id))
    assert event["role"] == "assistant"
    assert event["content"] == "Hello"
    assert event["message_id"] == event["entry_id"] == event["turn_id"] == str(reply_id)
    assert fakes.reply_sources == []


async def test_a_reply_id_follows_the_key_and_a_replay_neither_rewrites_nor_announces_again(
    monkeypatch: pytest.MonkeyPatch, fakes: Fakes
) -> None:
    sent = _sent_events(monkeypatch)
    first = await post_reply(SESSION, AGENT, USER, "Hello", "web:message-1")
    fakes.inserted = False

    again = await post_reply(SESSION, AGENT, USER, "Hello", "web:message-1")
    fakes.inserted = True
    other = await post_reply(SESSION, AGENT, USER, "Hello", "web:message-2")

    assert again == first
    assert other != first
    assert [event["message_id"] for _, _, event, _ in sent] == [str(first), str(other)]
    assert [row["message_id"] for row in fakes.assistant_rows] == [first, first, other]


async def test_a_failing_done_never_fails_the_reply(monkeypatch: pytest.MonkeyPatch, fakes: Fakes) -> None:
    async def broken(*args: object, **kwargs: object) -> int:
        raise ConnectionError("socket gone")

    monkeypatch.setattr("app.api.websocket.manager", SimpleNamespace(send_to_session=broken))

    reply_id = await post_reply(SESSION, AGENT, USER, "Hello", "web:message-1")

    assert fakes.assistant_rows[0]["message_id"] == reply_id


async def test_a_provider_session_gets_a_gateway_reply_source_and_no_assistant_row(
    monkeypatch: pytest.MonkeyPatch, fakes: Fakes
) -> None:
    sent = _sent_events(monkeypatch)
    session = ChatSessionRecord(
        id=SESSION.id, agent_id=AGENT.id, user_id=USER.id, source_channel="telegram", external_conv_id="tg-1"
    )

    reply_id = await post_reply(session, AGENT, USER, "Hello", "im:digest")

    assert fakes.reply_sources == [(AGENT.id, USER.id, session.id, "Hello", reply_id)]
    assert fakes.assistant_rows == []
    assert sent == []
