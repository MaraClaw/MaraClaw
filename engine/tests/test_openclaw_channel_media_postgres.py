import json
from contextlib import closing
from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from tests.test_openclaw_delayed_replies import append, transcript
from tests.test_openclaw_gateway_rpc import _Turn, wire_terminal
from tests.zalo_media_fixtures import MediaDatabase, channel_db, media_db, media_message, receipt_db

from app.api.websocket import manager
from app.core.domain.gateway import GatewayMessageStatus
from app.dao import gateway_message_dao
from app.dao.chat_dao import chat_session_dao
from app.dao.gateway_report_delivery_dao import gateway_report_delivery_dao
from app.dao.openclaw_turn_input_dao import TurnInput, openclaw_turn_input_dao
from app.db import session as db_session
from app.db.connection import DbConnection
from app.db.session import connection_ctx
from app.db.types import as_jsonb
from app.records.channel_media import StoredFile
from app.records.chat import ChatSessionRecord
from app.records.gateway_message import GatewayMessageRecord
from app.services import openclaw_channel_media, openclaw_gateway_rpc as rpc, openclaw_routing
from app.services.channels.channel_media import snapshot_reply_media
from app.services.channels.zalo_personal_intake import intake
from app.services.openclaw_gateway_delivery import settle_native_report
from app.services.openclaw_gateway_stream import streams_to_web
from app.services.openclaw_native_capacity import shutdown_native_capacity
from app.services.openclaw_turns import runtime_session_key
from app.services.shared_chat import is_canonical

__all__ = ["channel_db", "media_db", "receipt_db"]


@pytest.fixture
def statements(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every statement a ``DbConnection`` sends, once each (``fetchval`` delegates to ``fetchone``), in order."""
    seen: list[str] = []
    for method in ("fetchone", "fetchall", "execute", "executemany"):
        original = getattr(DbConnection, method)

        def counted(self: DbConnection, query: str, *args: Any, _original: Any = original, **kwargs: Any) -> Any:
            seen.append(query)
            return _original(self, query, *args, **kwargs)

        monkeypatch.setattr(DbConnection, method, counted)
    return seen


async def intake_media(world: MediaDatabase) -> tuple[StoredFile, GatewayMessageRecord]:
    """One accepted Zalo Personal event: its stored file and the queued gateway message that carries it."""
    await intake(world.connection, media_message(), download=AsyncMock(return_value=b"mounted input"))
    async with connection_ctx() as db:
        row = await db.fetchone("SELECT * FROM channel_event_media")
        assert row is not None
        file = StoredFile.model_validate(row["stored_file"])
        message = await gateway_message_dao.get_for_agent(UUID(str(row["gateway_message_id"])), world.agent.id)
    assert message is not None
    return file, message


async def add_media(world: MediaDatabase, ordinal: int, name: str) -> StoredFile:
    """A further file of the accepted event, at an explicit ordinal."""
    file = StoredFile(
        storage_key=f"{world.agent.id}/workspace/uploads/zalo/{name}",
        path=f"workspace/uploads/zalo/{name}",
        name=name,
        size=1,
        sha256="b" * 64,
        kind="file",
    )
    async with connection_ctx() as db:
        await db.execute(
            "INSERT INTO channel_event_media (config_id, provider, event_key, ordinal, gateway_message_id, stored_file) "
            "SELECT config_id, provider, event_key, %(ordinal)s, gateway_message_id, %(file)s "
            "FROM channel_event_media WHERE ordinal = 0",
            {"ordinal": ordinal, "file": as_jsonb(file.model_dump(mode="json"))},
        )
    return file


async def queue_web_message(
    world: MediaDatabase, session: ChatSessionRecord, routing_reason: str
) -> GatewayMessageRecord:
    return await gateway_message_dao.create(
        obj_in={
            "agent_id": world.agent.id,
            "sender_user_id": world.channel.db.user.id,
            "conversation_id": str(session.id),
            "content": "hello",
            "status": GatewayMessageStatus.PENDING,
            "routing_reason": routing_reason,
        }
    )


@pytest.mark.parametrize("media_db", ["local", "s3"], indirect=True)
async def test_native_rpc_rematerializes_accepted_bytes_and_uses_real_guest_paths(media_db, monkeypatch):
    world = media_db
    file, message = await intake_media(world)
    if world.server is not None:
        (world.root / file.path).unlink()
    turn = _Turn(monkeypatch, world.root)
    turn.agent = world.agent
    turn.message = message
    monkeypatch.setattr(rpc, "clear_stopped_guest_loss", AsyncMock())
    payloads = []

    def execute(_container, payload_name, _cancel):
        payload = json.loads((world.root / payload_name).read_text())
        guest_path = f"/home/node/custom-state/{file.path}"
        assert guest_path in payload["message"]
        assert (world.root / file.path).read_bytes() == b"mounted input"
        assert "MEDIA:/home/node/custom-state/workspace/" in payload["extraSystemPrompt"]
        assert set(payload) == {
            "version",
            "messageId",
            "sessionKey",
            "message",
            "modelRef",
            "extraSystemPrompt",
            "timeoutSeconds",
            "reportGateway",
        }
        payloads.append(payload)
        return wire_terminal(str(message.id))

    monkeypatch.setattr(rpc, "_execute", execute)
    try:
        outcome = await rpc.execute_gateway_turn(world.agent, message)
    finally:
        shutdown_native_capacity()
    assert isinstance(outcome, rpc.TerminalOutcome)
    assert len(payloads) == 1
    assert list(world.root.glob(".maraclaw-rpc-*")) == []


@pytest.mark.parametrize("attempts", [1, 2])
async def test_canonical_web_turn_reads_origin_and_media_in_one_statement_per_attempt(
    media_db, monkeypatch, statements, attempts
):
    # Given a web turn in the owner's canonical session, with no Personal header, no IM intent and no media.
    world = media_db
    session = await chat_session_dao.insert_primary_platform(world.agent.id, world.channel.db.user.id)
    message = await queue_web_message(world, session, "web")
    turn = _Turn(monkeypatch, world.root)
    turn.agent = world.agent
    monkeypatch.setattr(rpc, "clear_stopped_guest_loss", AsyncMock())
    monkeypatch.setattr(rpc, "response_guard", AsyncMock(return_value=None))
    versions: list[int] = []

    def execute(_relay, _container, payload_name, _cancel):
        versions.append(json.loads((world.root / payload_name).read_text())["version"])
        return wire_terminal(str(message.id))

    monkeypatch.setattr(rpc.DeltaRelay, "execute", execute)

    # When it is dispatched once per attempt.
    try:
        statements.clear()
        for attempt in range(1, attempts + 1):
            assert isinstance(
                await rpc.execute_gateway_turn(world.agent, message, attempt=attempt), rpc.TerminalOutcome
            )
    finally:
        shutdown_native_capacity()

    # Then it streams to the web and each attempt costs exactly one statement, not five.
    assert versions == [2] * attempts
    assert len(statements) == attempts


async def test_turn_input_reads_session_origin_zalo_reply_and_ordered_media_in_one_statement(media_db, statements):
    world = media_db
    file, message = await intake_media(world)
    # Inserted out of order: the projection, not the heap, orders the refs.
    later, earlier = await add_media(world, 2, "two.pdf"), await add_media(world, 1, "one.pdf")

    statements.clear()
    turn_input = await openclaw_turn_input_dao.load(message)

    assert len(statements) == 1
    # A provider turn is queued on the owner's canonical session; the Zalo chat is only its reply destination.
    assert turn_input.session is not None
    assert is_canonical(turn_input.session)
    assert (turn_input.personal_burst, turn_input.im_origin, turn_input.zalo_reply) == (False, True, True)
    assert turn_input.media == (file, earlier, later)
    assert streams_to_web(turn_input) is False


async def test_turn_input_scopes_the_session_zalo_reply_and_receipts_to_the_agent_but_not_the_im_origin(media_db):
    world = media_db
    _, message = await intake_media(world)
    foreign = await openclaw_turn_input_dao.load(replace(message, agent_id=uuid4()))
    assert foreign == TurnInput(None, False, True, False, ())


@pytest.mark.parametrize(
    "change",
    [
        "UPDATE chat_sessions SET external_conv_id = 'zalo_personal:2:group' WHERE source_channel = 'zalo_personal'",
        "UPDATE chat_sessions SET external_conv_id = 'whatsapp:1:peer' WHERE source_channel = 'zalo_personal'",
        "UPDATE chat_sessions SET source_channel = 'slack' WHERE source_channel = 'zalo_personal'",
    ],
)
async def test_zalo_reply_needs_a_one_to_one_zalo_personal_session(media_db, change):
    world = media_db
    file, message = await intake_media(world)
    async with connection_ctx() as db:
        await db.execute(change)
    turn_input = await openclaw_turn_input_dao.load(message)
    assert (turn_input.im_origin, turn_input.zalo_reply, turn_input.media) == (True, False, (file,))


@pytest.mark.parametrize("conversation_id", [None, "", "not-a-uuid", f"task:{uuid4()}:{uuid4()}", str(uuid4())])
async def test_a_conversation_id_naming_no_session_does_not_stream_but_keeps_its_media(media_db, conversation_id):
    world = media_db
    file, message = await intake_media(world)
    turn_input = await openclaw_turn_input_dao.load(replace(message, conversation_id=conversation_id))
    assert turn_input.session is None
    assert turn_input.media == (file,)
    assert streams_to_web(turn_input) is False


async def test_a_provider_turn_on_the_canonical_web_session_stays_final_only(media_db):
    world = media_db
    session = await chat_session_dao.insert_primary_platform(world.agent.id, world.channel.db.user.id)
    web = await queue_web_message(world, session, "web")
    provider = await queue_web_message(world, session, "selected_model")
    intent = await gateway_report_delivery_dao.create_intent(
        message_id=provider.id, destination_kind="im", destination_id=uuid4(), tenant_id=world.agent.tenant_id
    )
    assert intent is not None
    assert [streams_to_web(await openclaw_turn_input_dao.load(message)) for message in (web, provider)] == [True, False]


async def test_an_unreadable_media_ref_refuses_the_turn_before_submission(media_db, monkeypatch):
    world = media_db
    _, message = await intake_media(world)
    async with connection_ctx() as db:
        await db.execute("UPDATE channel_event_media SET stored_file = '{}'::jsonb")
    turn = _Turn(monkeypatch, world.root)
    turn.agent = world.agent
    executed: list[object] = []
    monkeypatch.setattr(rpc, "_execute", lambda *args: executed.append(args))
    monkeypatch.setattr(rpc.DeltaRelay, "execute", lambda *args: executed.append(args))
    try:
        outcome = await rpc.execute_gateway_turn(world.agent, message)
    finally:
        shutdown_native_capacity()
    assert outcome == rpc.NotAdmittedOutcome(str(message.id), "not_submitted", "prepare_failed", None)
    assert executed == []
    assert list(world.root.glob(".maraclaw-rpc-*")) == []


@pytest.mark.parametrize("media_db", ["local", "s3"], indirect=True)
async def test_no_pool_connection_is_held_while_media_is_materialized_or_the_guest_runs(media_db, monkeypatch):
    world = media_db
    file, message = await intake_media(world)
    if world.server is not None:
        (world.root / file.path).unlink()
    pool = db_session.get_pool()
    in_use: list[tuple[str, int]] = []

    def record(stage: str) -> None:
        stats = pool.get_stats()
        in_use.append((stage, stats["pool_size"] - stats["pool_available"]))

    materialize = openclaw_channel_media.materialize_for_guest

    async def materialize_recorded(agent, stored):
        record("materialize")
        return await materialize(agent, stored)

    def execute(_container, payload_name, _cancel):
        record("exec")
        return wire_terminal(str(message.id))

    turn = _Turn(monkeypatch, world.root)
    turn.agent = world.agent
    monkeypatch.setattr(rpc, "clear_stopped_guest_loss", AsyncMock())
    monkeypatch.setattr(openclaw_channel_media, "materialize_for_guest", materialize_recorded)
    monkeypatch.setattr(rpc, "_execute", execute)
    try:
        assert isinstance(await rpc.execute_gateway_turn(world.agent, message), rpc.TerminalOutcome)
    finally:
        shutdown_native_capacity()
    assert in_use == [("materialize", 0), ("exec", 0)]


@pytest.mark.parametrize("source", ["marker", "flattened", "wrong_run", "wrong_session", "attempt_2", "attempt_3"])
@pytest.mark.parametrize("media_db", ["local", "s3"], indirect=True)
async def test_normal_terminal_file_only_completion_is_durable_and_visible(media_db, monkeypatch, source):
    world = media_db
    await intake(world.connection, media_message(), download=AsyncMock(return_value=b"input"))
    async with connection_ctx() as db:
        row = await db.fetchone("SELECT gateway_message_id FROM channel_event_media")
        assert row is not None
        await db.execute("UPDATE gateway_messages SET status='delivered', delivered_at=now()")
        message = await gateway_message_dao.get_for_agent(UUID(str(row["gateway_message_id"])), world.agent.id)
    assert message is not None
    output = world.root / "workspace/result.pdf"
    output.write_bytes(b"durable generated file")
    marker = "MEDIA:/home/node/custom-state/workspace/result.pdf"
    with closing(transcript(world.root / "agents/main/agent/openclaw-agent.sqlite")) as sqlite:
        sqlite.execute(
            "INSERT INTO session_windows VALUES (?, ?)",
            ("physical", runtime_session_key(message) if source != "wrong_session" else "different"),
        )
        run = {"wrong_run": str(uuid4()), "attempt_2": f"{message.id}:2", "attempt_3": f"{message.id}:3"}
        append(sqlite, "physical", 1, run=run.get(source, str(message.id)), text=marker)
        monkeypatch.setattr(openclaw_routing, "_claim_wake", AsyncMock(return_value=message))
        monkeypatch.setattr(
            rpc,
            "execute_gateway_turn",
            AsyncMock(
                return_value=rpc.TerminalOutcome(
                    str(message.id), str(message.id), "ok", marker if source == "marker" else "", None
                )
            ),
        )
        send = AsyncMock()
        monkeypatch.setattr(manager, "send_to_session", send)
        await openclaw_routing._run_inbox_wake(world.agent, "", message.id)
    async with connection_ctx() as db:
        completed = await gateway_message_dao.get_for_agent(message.id, world.agent.id)
        assistant = await db.fetchone("SELECT content, attachments FROM chat_messages WHERE role='assistant'")
    assert completed is not None
    assert completed.status == GatewayMessageStatus.COMPLETED
    assert assistant is not None
    if source in ("wrong_run", "wrong_session"):
        assert completed.result == "The agent completed the request without a text response."
        assert not assistant["attachments"]
    else:
        assert completed.result == marker
        assert assistant == {"content": "", "attachments": [{"path": "workspace/result.pdf", "name": "result.pdf"}]}
        assert send.await_args is not None
        event = send.await_args.args[2]
        assert event["content"] == ""
        assert event["attachments"] == assistant["attachments"]
        cleaned, files = await snapshot_reply_media(world.agent, completed.result)
        assert cleaned == ""
        assert len(files) == 1
        assert await world.storage.read_bytes_bounded(files[0].storage_key, files[0].size) == output.read_bytes()


@pytest.mark.parametrize("source", ["missing", "symlink", "foreign"])
async def test_invalid_output_file_has_explicit_durable_failure_without_attachment(media_db, tmp_path, source):
    world = media_db
    await intake(world.connection, media_message(), download=AsyncMock(return_value=b"input"))
    async with connection_ctx() as db:
        row = await db.fetchone("SELECT gateway_message_id FROM channel_event_media")
        assert row is not None
        await db.execute("UPDATE gateway_messages SET status='delivered', delivered_at=now()")
    marker = "MEDIA:/home/node/custom-state/workspace/result.pdf"
    if source == "symlink":
        secret = tmp_path / "secret.pdf"
        secret.write_bytes(b"foreign")
        (world.root / "workspace/result.pdf").symlink_to(secret)
    elif source == "foreign":
        marker = "MEDIA:/home/node/custom-state/enterprise_info/secret.pdf"
    report = await settle_native_report(world.agent, UUID(str(row["gateway_message_id"])), marker)
    assert report is not None
    assert report.message.result is not None
    assert "could not return the generated file" in report.message.result
    async with connection_ctx() as db:
        assistant = await db.fetchone("SELECT content, attachments FROM chat_messages WHERE role='assistant'")
    assert assistant is not None
    assert not assistant["attachments"]
