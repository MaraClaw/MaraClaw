import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import TypeAdapter

from app.api import chat_sessions, websocket
from app.config import get_settings
from app.core.domain.users import UserRole
from app.core.json_types import JsonObject, json_loads_object
from app.core.security import get_current_user
from app.db.pool import close_pool, init_pool
from app.db.session import transaction
from app.records.agent import AgentRecord
from app.records.chat import ChatMessageRecord, ChatSessionRecord
from app.records.chat_goal_operation import GoalHold
from app.records.user import UserRecord
from app.schemas.chat_wire import ChatRejectionReason
from app.services import chat_submissions, chat_tickets, shared_chat
from app.services.chat_goal_command import GoalCommand, GoalCommandKind
from app.services.chat_submissions import ChatSubmission, SubmissionTooLongError
from app.services.shared_chat import read_only_detail
from app.services.storage_runtime import LocalStorageBackend

pytest_plugins = ("test_chat_submission_postgres",)


@pytest.fixture
async def canonical_receipt_db(receipt_db):
    """The receipt database's session, promoted to its owner's canonical conversation."""
    async with transaction(receipt_db.first):
        await receipt_db.first.execute(
            "UPDATE chat_sessions SET is_primary = TRUE WHERE id = %(id)s", {"id": receipt_db.session_id}
        )
    return receipt_db


def _session_for(source: str, agent: AgentRecord, owner_id: UUID) -> ChatSessionRecord:
    """canonical: web + primary; web: a non-primary fixture row; agent and trigger: their own channels."""
    return ChatSessionRecord(
        id=uuid4(),
        agent_id=agent.id,
        user_id=owner_id,
        source_channel="web" if source == "canonical" else source,
        is_primary=source == "canonical",
    )


@pytest.mark.parametrize("source", ["canonical", "web", "agent", "trigger"])
@pytest.mark.parametrize("viewer", ["owner", "member", "creator", "platform_admin", "org_admin", "agent_admin"])
async def test_locked_submission_replay_access_matrix(monkeypatch, source, viewer):
    user = UserRecord(id=uuid4(), role=UserRole(viewer) if viewer not in ("owner", "creator") else UserRole.MEMBER)
    agent = AgentRecord(id=uuid4(), name="Agent", creator_id=user.id if viewer == "creator" else uuid4())
    session = _session_for(source, agent, user.id if viewer == "owner" else uuid4())
    submission = ChatSubmission(client_submission_id=uuid4(), content="existing receipt")
    receipt = ChatMessageRecord(
        id=uuid4(),
        user_id=user.id,
        agent_id=agent.id,
        role="user",
        content=submission.content,
        conversation_id=str(session.id),
        client_submission_id=submission.client_submission_id,
        submission_fingerprint=submission.fingerprint(),
    )
    state = SimpleNamespace(in_transaction=False, locked=False)

    @asynccontextmanager
    async def connection():
        state.in_transaction = True
        try:
            yield
        finally:
            state.in_transaction = False

    async def lock(session_id, agent_id):
        assert state.in_transaction
        assert (session_id, agent_id) == (session.id, agent.id)
        state.locked = True
        return session

    async def find(_candidate):
        assert state.locked
        assert state.in_transaction
        return receipt

    find_receipt = AsyncMock(side_effect=find)
    prepare = AsyncMock(side_effect=AssertionError("Replay must not prepare a turn"))
    monkeypatch.setattr(chat_submissions, "connection_ctx", connection)
    monkeypatch.setattr(chat_submissions.chat_session_dao, "lock_for_agent", lock)
    monkeypatch.setattr(chat_submissions.chat_message_dao, "find_submission", find_receipt)
    monkeypatch.setattr(chat_submissions, "prepare_openclaw_message", prepare)

    if viewer not in ("owner", "org_admin"):
        with pytest.raises(HTTPException) as error:
            await chat_submissions.accept_submission(submission, user=user, agent=agent, session_id=session.id)
        assert error.value.status_code == 403
        find_receipt.assert_not_awaited()
    else:
        accepted = await chat_submissions.accept_submission(submission, user=user, agent=agent, session_id=session.id)
        assert accepted.replayed
        assert accepted.message.id == receipt.id
    assert state.locked
    prepare.assert_not_awaited()


@pytest.mark.parametrize("source", ["canonical", "web", "agent", "trigger"])
@pytest.mark.parametrize("viewer", ["owner", "member", "creator", "platform_admin", "org_admin", "agent_admin"])
async def test_new_submission_access_and_write_guard(monkeypatch, source, viewer):
    user = UserRecord(id=uuid4(), role=UserRole(viewer) if viewer not in ("owner", "creator") else UserRole.MEMBER)
    agent = AgentRecord(id=uuid4(), name="Agent", creator_id=user.id if viewer == "creator" else uuid4())
    session = _session_for(source, agent, user.id if viewer == "owner" else uuid4())
    callers_canonical = ChatSessionRecord(
        id=uuid4(), agent_id=agent.id, user_id=user.id, source_channel="web", is_primary=True
    )
    state = SimpleNamespace(in_transaction=False)

    @asynccontextmanager
    async def connection():
        state.in_transaction = True
        try:
            yield
        finally:
            state.in_transaction = False

    async def reserve(candidate):
        return candidate

    async def ensure(agent_id, user_id):
        assert not state.in_transaction
        assert (agent_id, user_id) == (agent.id, user.id)
        return callers_canonical

    ensure_canonical = AsyncMock(side_effect=ensure)
    prepare = AsyncMock()
    charge = AsyncMock()
    enqueue = AsyncMock()
    monkeypatch.setattr(shared_chat, "ensure_canonical_session", ensure_canonical)
    monkeypatch.setattr(chat_submissions, "connection_ctx", connection)
    monkeypatch.setattr(chat_submissions.chat_session_dao, "lock_for_agent", AsyncMock(return_value=session))
    monkeypatch.setattr(chat_submissions.chat_session_dao, "update", AsyncMock(return_value=session))
    monkeypatch.setattr(chat_submissions.chat_message_dao, "find_submission", AsyncMock(return_value=None))
    monkeypatch.setattr(chat_submissions.chat_message_dao, "reserve_submission", reserve)
    monkeypatch.setattr(chat_submissions, "check_agent_expired", AsyncMock())
    monkeypatch.setattr(chat_submissions, "prepare_openclaw_message", prepare)
    monkeypatch.setattr(chat_submissions, "charge_conversation_quota", charge)
    monkeypatch.setattr(chat_submissions, "enqueue_prepared_openclaw_message", enqueue)
    submission = ChatSubmission(client_submission_id=uuid4(), content="new message")
    writable = (viewer == "owner" and source in ("canonical", "agent")) or (viewer == "org_admin" and source == "agent")

    if viewer not in ("owner", "org_admin") or not writable:
        with pytest.raises(HTTPException) as error:
            await chat_submissions.accept_submission(submission, user=user, agent=agent, session_id=session.id)
        if viewer in ("owner", "org_admin"):
            assert error.value.status_code == 409
            assert error.value.detail == read_only_detail(callers_canonical.id)
            ensure_canonical.assert_awaited_once()
        else:
            assert error.value.status_code == 403
            ensure_canonical.assert_not_awaited()
        prepare.assert_not_awaited()
        charge.assert_not_awaited()
        enqueue.assert_not_awaited()
    else:
        accepted = await chat_submissions.accept_submission(submission, user=user, agent=agent, session_id=session.id)
        assert not accepted.replayed
        assert (accepted.message.user_id, accepted.message.conversation_id) == (user.id, str(session.id))
        charge.assert_awaited_once_with(user)
        enqueue.assert_awaited_once_with(
            prepare.return_value, sender_user_id=user.id, conversation_id=str(session.id), deduplicate=False
        )
        ensure_canonical.assert_not_awaited()


@pytest.mark.parametrize("with_attachments", [False, True])
async def test_socket_receipt_reconnect_history_and_conflict(
    canonical_receipt_db, monkeypatch, tmp_path, with_attachments
):
    db = canonical_receipt_db
    binding = chat_tickets.ChatTicketBinding(
        user_id=db.user.id,
        tenant_id=uuid4(),
        agent_id=db.agent.id,
        session_id=db.session_id,
        auth_deadline=int(time.time()) + 3600,
        auth_generation=0,
    )
    monkeypatch.setattr(chat_tickets, "redeem", AsyncMock(return_value=binding))
    monkeypatch.setattr(chat_tickets, "authorize", AsyncMock(return_value=(db.user, db.agent, "manage")))
    monkeypatch.setattr(websocket.manager, "connect", AsyncMock())
    monkeypatch.setattr(websocket.manager, "disconnect", AsyncMock())
    monkeypatch.setattr(websocket.manager, "send_to_session", AsyncMock())

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        await init_pool(conninfo=db.conninfo, min_size=1, max_size=2)
        try:
            yield
        finally:
            await close_pool()

    app = FastAPI(lifespan=lifespan)
    app.include_router(websocket.router)
    app.include_router(chat_sessions.router)
    app.dependency_overrides[get_current_user] = lambda: db.user
    socket_path = f"/ws/chat/{db.agent.id}?ticket=qa&session_id={db.session_id}"
    session_path = f"/api/agents/{db.agent.id}/sessions/{db.session_id}"
    submission_id = str(uuid4())
    envelope: dict[str, object] = {
        "content": "hello",
        "display_content": "visible",
        "client_submission_id": submission_id,
    }
    refs = [{"path": "workspace/uploads/report.docx", "name": "Report.docx"}]
    if with_attachments:
        file = tmp_path / str(db.agent.id) / refs[0]["path"]
        file.parent.mkdir(parents=True)
        file.write_bytes(b"file reference only")
        monkeypatch.setattr(chat_submissions, "get_storage_backend", lambda: LocalStorageBackend(str(tmp_path)))
        envelope["attachments"] = refs

    with TestClient(app) as client:
        with client.websocket_connect(socket_path) as socket:
            assert socket.receive_json()["type"] == "connected"
            socket.send_json(envelope)
            accepted = json_loads_object(socket.receive_text())
            assert accepted["type"] == "turn_accepted"
            assert accepted["session_id"] == str(db.session_id)
            assert accepted["client_submission_id"] == submission_id
            assert socket.receive_json() == {"type": "status", "content": "thinking"}

        with client.websocket_connect(socket_path) as socket:
            assert socket.receive_json()["type"] == "connected"
            socket.send_json(envelope)
            assert socket.receive_json() == accepted
            socket.send_json({**envelope, "content": ""})
            conflict = json_loads_object(socket.receive_text())
            assert conflict["reason"] == "submission_conflict"
            assert conflict["client_submission_id"] == submission_id
            socket.send_json({"content": "hello"})
            assert socket.receive_json()["reason"] == "invalid_submission_id"

            history = client.get(session_path + "/messages")
            assert history.status_code == 200
            rows = TypeAdapter(list[JsonObject]).validate_json(history.content)
            assert [(row["message_id"], row["client_submission_id"]) for row in rows] == [
                (accepted["message_id"], submission_id)
            ]
            if with_attachments:
                assert rows[0]["attachments"] == refs
            else:
                assert "attachments" not in rows[0]
            socket.send_json(envelope)
            assert socket.receive_json() == accepted
        assert client.get(session_path + "/messages").status_code == 200


async def test_enqueue_failure_rolls_back_receipt_charge_session_and_gateway(canonical_receipt_db, monkeypatch):
    db = canonical_receipt_db
    original_enqueue = chat_submissions.enqueue_prepared_openclaw_message

    async def fail_after_enqueue(prepared, *, sender_user_id, conversation_id, deduplicate):
        await original_enqueue(
            prepared, sender_user_id=sender_user_id, conversation_id=conversation_id, deduplicate=deduplicate
        )
        raise RuntimeError("injected after durable enqueue")

    monkeypatch.setattr(chat_submissions, "enqueue_prepared_openclaw_message", fail_after_enqueue)
    with pytest.raises(RuntimeError, match="injected after durable enqueue"):
        async with transaction(db.first):
            await chat_submissions.accept_submission(
                ChatSubmission(client_submission_id=uuid4(), content="hello"),
                user=db.user,
                agent=db.agent,
                session_id=db.session_id,
            )

    async with transaction(db.second):
        stored = await db.second.fetchone(
            "SELECT (SELECT count(*) FROM chat_messages) AS messages, "
            "(SELECT count(*) FROM gateway_messages) AS enqueued, "
            "(SELECT quota_messages_used FROM users WHERE id = %(user)s) AS charged, "
            "title, last_message_at FROM chat_sessions WHERE id = %(session)s",
            {"user": db.user.id, "session": db.session_id},
        )
    assert stored == {"messages": 0, "enqueued": 0, "charged": 0, "title": "Session QA", "last_message_at": None}


async def test_failed_session_delete_retains_receipt_and_parent(receipt_db, monkeypatch):
    db = receipt_db
    async with transaction(db.first):
        await db.first.execute(
            "UPDATE chat_sessions SET source_channel = 'agent' WHERE id = %(id)s", {"id": db.session_id}
        )
        accepted = await chat_submissions.accept_submission(
            ChatSubmission(client_submission_id=uuid4(), content="hello"),
            user=db.user,
            agent=db.agent,
            session_id=db.session_id,
        )
    # The session is deleted first, so failing the message delete is what proves the rollback.
    monkeypatch.setattr(
        chat_sessions.chat_message_dao,
        "delete_for_conversation",
        AsyncMock(side_effect=RuntimeError("delete failed")),
    )

    with pytest.raises(RuntimeError, match="delete failed"):
        async with transaction(db.first):
            await chat_sessions.delete_session(db.agent.id, db.session_id, db.user)

    async with transaction(db.second):
        retained = await db.second.fetchone(
            "SELECT (SELECT count(*) FROM chat_sessions) AS sessions, id, client_submission_id "
            "FROM chat_messages WHERE id = %(id)s",
            {"id": accepted.message.id},
        )
    assert retained == {
        "sessions": 1,
        "id": accepted.message.id,
        "client_submission_id": accepted.message.client_submission_id,
    }


@pytest.mark.parametrize("field", ["content", "display_content", "file_name"])
@pytest.mark.parametrize("offset", [-1, 0, 1], ids=["under", "at", "over"])
async def test_text_limit_boundary_refuses_before_any_lock_or_write(canonical_receipt_db, monkeypatch, field, offset):
    db = canonical_receipt_db
    settings = get_settings()
    limit = {"content": 12, "display_content": 12, "file_name": 8}[field]
    for name in ("CHAT_CONTENT_MAX_CHARS", "CHAT_DISPLAY_CONTENT_MAX_CHARS", "CHAT_FILE_NAME_MAX_CHARS"):
        monkeypatch.setattr(settings, name, limit)
    text = {"content": "x", "display_content": "x", "file_name": "x"}
    text[field] = "é" * (limit + offset)  # characters, not bytes
    submission = ChatSubmission(
        client_submission_id=uuid4(),
        content=text["content"],
        display_content=text["display_content"],
        file_name=text["file_name"],
    )
    lock = AsyncMock(side_effect=AssertionError("An over-limit submission must not take the session lock"))
    if offset > 0:
        monkeypatch.setattr(chat_submissions.chat_session_dao, "lock_for_agent", lock)
        with pytest.raises(SubmissionTooLongError) as refused:
            await chat_submissions.accept_submission(submission, user=db.user, agent=db.agent, session_id=db.session_id)
        assert refused.value.limit == limit
        assert refused.value.reason == (
            ChatRejectionReason.FILE_NAME_TOO_LONG if field == "file_name" else ChatRejectionReason.MESSAGE_TOO_LONG
        )
        lock.assert_not_awaited()
    else:
        async with transaction(db.first):
            accepted = await chat_submissions.accept_submission(
                submission, user=db.user, agent=db.agent, session_id=db.session_id
            )
        assert accepted.message.content == submission.saved_content()  # stored whole, never truncated
    async with transaction(db.second):
        stored = await db.second.fetchone(
            "SELECT (SELECT count(*) FROM chat_messages) AS messages, (SELECT count(*) FROM gateway_messages) AS enqueued"
        )
    assert stored == {"messages": int(offset <= 0), "enqueued": int(offset <= 0)}


@pytest.fixture
def lock_transaction(monkeypatch):
    """accept_submission with every collaborator replaced, recording the order of what runs inside the session lock."""
    state = SimpleNamespace(in_transaction=False, events=[], updates=[], has_messages=False, session=None)

    @asynccontextmanager
    async def connection():
        state.in_transaction = True
        try:
            yield
        finally:
            state.in_transaction = False

    async def lock(_session_id, _agent_id):
        assert state.in_transaction
        return state.session

    async def probe(**_kwargs):
        assert state.in_transaction
        state.events.append("probe")
        return state.has_messages

    async def reserve(candidate):
        assert state.in_transaction
        state.events.append("reserve")
        return candidate

    async def update(*, db_obj, obj_in):
        state.updates.append(obj_in)
        return db_obj

    history = AsyncMock(side_effect=AssertionError("Accepting a turn must not read the transcript"))
    state.history = history
    monkeypatch.setattr(chat_submissions, "connection_ctx", connection)
    monkeypatch.setattr(chat_submissions.chat_session_dao, "lock_for_agent", lock)
    monkeypatch.setattr(chat_submissions.chat_session_dao, "update", update)
    monkeypatch.setattr(chat_submissions.chat_message_dao, "find_submission", AsyncMock(return_value=None))
    monkeypatch.setattr(chat_submissions.chat_message_dao, "list_recent", history)
    monkeypatch.setattr(chat_submissions.chat_message_dao, "conversation_has_messages", probe)
    monkeypatch.setattr(chat_submissions.chat_message_dao, "reserve_submission", reserve)
    monkeypatch.setattr(chat_submissions, "check_agent_expired", AsyncMock())
    monkeypatch.setattr(chat_submissions, "prepare_openclaw_message", AsyncMock())
    monkeypatch.setattr(chat_submissions, "charge_conversation_quota", AsyncMock())
    monkeypatch.setattr(chat_submissions, "enqueue_prepared_openclaw_message", AsyncMock())
    return state


async def accept_into(
    state, submission: ChatSubmission, *, title: str, source_channel: str = "web", is_group: bool = False
):
    user = UserRecord(id=uuid4())
    agent = AgentRecord(id=uuid4(), name="Agent", creator_id=uuid4())
    state.session = ChatSessionRecord(
        id=uuid4(),
        agent_id=agent.id,
        user_id=user.id,
        source_channel=source_channel,
        is_primary=source_channel == "web" and not is_group,
        is_group=is_group,
        title=title,
    )
    return await chat_submissions.accept_submission(submission, user=user, agent=agent, session_id=state.session.id)


@pytest.mark.parametrize(
    ("content", "display_content", "file_name", "expected"),
    [
        ("x" * 60, "", "", "x" * 40),
        ("raw model text", "shown text", "", "shown text"),
        ("", "", "notes.txt", "📎 notes.txt"),
    ],
)
async def test_first_message_titles_the_default_session_from_an_existence_probe_before_the_reservation(
    lock_transaction, content, display_content, file_name, expected
):
    submission = ChatSubmission(
        client_submission_id=uuid4(), content=content, display_content=display_content, file_name=file_name
    )

    await accept_into(lock_transaction, submission, title="Session 7")

    assert lock_transaction.events == ["probe", "reserve"]
    assert lock_transaction.updates[0]["title"] == expected
    lock_transaction.history.assert_not_awaited()


async def test_later_message_keeps_the_title_and_reads_no_transcript(lock_transaction):
    lock_transaction.has_messages = True
    submission = ChatSubmission(client_submission_id=uuid4(), content="second message")

    await accept_into(lock_transaction, submission, title="Session 7")

    assert lock_transaction.events == ["probe", "reserve"]
    assert [set(update) for update in lock_transaction.updates] == [{"last_message_at"}]
    lock_transaction.history.assert_not_awaited()


async def test_an_already_titled_session_skips_the_existence_probe(lock_transaction):
    submission = ChatSubmission(client_submission_id=uuid4(), content="first in a named session")

    await accept_into(lock_transaction, submission, title="Quarterly plan")

    assert lock_transaction.events == ["reserve"]
    assert [set(update) for update in lock_transaction.updates] == [{"last_message_at"}]
    lock_transaction.history.assert_not_awaited()


@pytest.fixture
def goal_spies(lock_transaction, monkeypatch):
    """The collaborators a turn needs and a command must not touch, replaced by spies; `record` saves a command."""
    hold = GoalHold("web:held", uuid4(), attempts=1)

    async def record(command, origin):
        assert lock_transaction.in_transaction
        lock_transaction.events.append("record")
        spies.recorded.append((command, origin.key))
        return hold

    spies = SimpleNamespace(
        prepare=AsyncMock(),
        quota=AsyncMock(),
        workspace=AsyncMock(),
        daily=AsyncMock(),
        enqueue=AsyncMock(),
        hold=hold,
        recorded=[],
    )
    monkeypatch.setattr(chat_submissions, "record_goal_command", record)
    monkeypatch.setattr(chat_submissions, "prepare_openclaw_message", spies.prepare)
    monkeypatch.setattr(chat_submissions, "charge_conversation_quota", spies.quota)
    monkeypatch.setattr(chat_submissions, "ensure_workspace_within_quota", spies.workspace)
    monkeypatch.setattr(chat_submissions, "charge_agent_daily_message", spies.daily)
    monkeypatch.setattr(chat_submissions, "enqueue_prepared_openclaw_message", spies.enqueue)
    return spies


@pytest.mark.parametrize(
    ("text", "kind", "checks_the_model"),
    [
        ("/goal status", GoalCommandKind.STATUS, False),
        ("/goal pause", GoalCommandKind.PAUSE, False),
        ("/goal start summarise", GoalCommandKind.START, True),
        ("/goal summarise", GoalCommandKind.START, True),
    ],
)
async def test_a_goal_command_is_stored_as_typed_and_consumed_without_a_turn_or_a_charge(
    lock_transaction, goal_spies, text, kind, checks_the_model
):
    submission = ChatSubmission(client_submission_id=uuid4(), content=text)

    accepted = await accept_into(lock_transaction, submission, title="Session 7")

    assert accepted.command is not None
    assert accepted.command.kind is kind
    assert accepted.message.content == text
    assert accepted.goal == goal_spies.hold
    assert goal_spies.recorded == [(accepted.command, f"web:{accepted.message.id}")]
    assert goal_spies.prepare.await_count == int(checks_the_model)
    for spy in (goal_spies.quota, goal_spies.workspace, goal_spies.daily, goal_spies.enqueue):
        spy.assert_not_awaited()
    assert lock_transaction.events == ["probe", "reserve", "record"]
    assert set(lock_transaction.updates[0]) == {"last_message_at", "title"}


async def test_a_plain_message_still_prepares_charges_and_enqueues_one_turn(lock_transaction, goal_spies):
    submission = ChatSubmission(client_submission_id=uuid4(), content="hello")

    accepted = await accept_into(lock_transaction, submission, title="Session 7")

    assert (accepted.command, accepted.goal, goal_spies.recorded) == (None, None, [])
    for spy in (goal_spies.prepare, goal_spies.quota, goal_spies.workspace, goal_spies.daily, goal_spies.enqueue):
        spy.assert_awaited_once()


@pytest.mark.parametrize(
    ("content", "display_content", "file_name", "kind"),
    [
        ("raw model text", "/goal status", "", GoalCommandKind.STATUS),
        ("/goalpost x", "", "", None),
        ("please /goal x", "", "", None),
        ("/goal x", "", "notes.txt", None),
        ("/goal x [image_data:AAAA]", "", "", None),
    ],
    ids=["display-text", "word-prefix", "mid-sentence", "file-name", "inline-image"],
)
async def test_only_the_text_the_user_typed_is_read_as_a_command(
    lock_transaction, goal_spies, content, display_content, file_name, kind
):
    submission = ChatSubmission(
        client_submission_id=uuid4(), content=content, display_content=display_content, file_name=file_name
    )

    accepted = await accept_into(lock_transaction, submission, title="Session 7")

    assert (accepted.command.kind if accepted.command is not None else None) is kind
    assert goal_spies.enqueue.await_count == int(kind is None)


async def test_a_replayed_command_carries_its_command_and_checks_nothing(lock_transaction, goal_spies, monkeypatch):
    submission = ChatSubmission(client_submission_id=uuid4(), content="/goal pause")
    stored = ChatMessageRecord(
        id=uuid4(),
        user_id=uuid4(),
        agent_id=uuid4(),
        role="user",
        content="/goal pause",
        client_submission_id=submission.client_submission_id,
        submission_fingerprint=submission.fingerprint(),
    )
    monkeypatch.setattr(chat_submissions.chat_message_dao, "find_submission", AsyncMock(return_value=stored))

    accepted = await accept_into(lock_transaction, submission, title="Session 7")

    assert accepted.replayed
    assert accepted.command == GoalCommand(GoalCommandKind.PAUSE)
    assert (accepted.goal, goal_spies.recorded) == (None, [])
    goal_spies.prepare.assert_not_awaited()


NON_WEB_SESSIONS = [
    pytest.param("slack", True, id="slack-group"),
    pytest.param("agent", False, id="agent"),
    pytest.param("whatsapp", True, id="whatsapp-group"),
]


@pytest.mark.parametrize(("source_channel", "is_group"), NON_WEB_SESSIONS)
async def test_a_goal_typed_into_a_provider_or_agent_session_stays_a_plain_turn(
    lock_transaction, goal_spies, source_channel, is_group
):
    submission = ChatSubmission(client_submission_id=uuid4(), content="/goal Do it")

    accepted = await accept_into(
        lock_transaction, submission, title="Session 7", source_channel=source_channel, is_group=is_group
    )

    assert accepted.command is None
    for spy in (goal_spies.prepare, goal_spies.quota, goal_spies.workspace, goal_spies.daily, goal_spies.enqueue):
        spy.assert_awaited_once()


async def test_a_goal_typed_into_a_web_group_session_is_still_a_command(lock_transaction, goal_spies):
    submission = ChatSubmission(client_submission_id=uuid4(), content="/goal Do it")

    accepted = await accept_into(lock_transaction, submission, title="Session 7", source_channel="web", is_group=True)

    assert accepted.command == GoalCommand(GoalCommandKind.START, "Do it")
    goal_spies.prepare.assert_awaited_once()
    for spy in (goal_spies.quota, goal_spies.workspace, goal_spies.daily, goal_spies.enqueue):
        spy.assert_not_awaited()


@pytest.mark.parametrize(("source_channel", "is_group"), NON_WEB_SESSIONS)
async def test_a_replayed_goal_of_a_provider_or_agent_session_carries_no_command(
    lock_transaction, goal_spies, monkeypatch, source_channel, is_group
):
    submission = ChatSubmission(client_submission_id=uuid4(), content="/goal pause")
    stored = ChatMessageRecord(
        id=uuid4(),
        user_id=uuid4(),
        agent_id=uuid4(),
        role="user",
        content="/goal pause",
        client_submission_id=submission.client_submission_id,
        submission_fingerprint=submission.fingerprint(),
    )
    monkeypatch.setattr(chat_submissions.chat_message_dao, "find_submission", AsyncMock(return_value=stored))

    accepted = await accept_into(
        lock_transaction, submission, title="Session 7", source_channel=source_channel, is_group=is_group
    )

    assert accepted.replayed
    assert accepted.command is None
    goal_spies.prepare.assert_not_awaited()
