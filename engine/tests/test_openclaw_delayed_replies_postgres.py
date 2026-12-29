from collections import Counter
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from sqlite3 import Connection
from uuid import UUID, uuid4, uuid5

import anyio
import pytest

import test_shared_gateway_postgres as shared_fixtures
from app.core.domain.gateway import GatewayMessageStatus
from app.dao.chat_dao import chat_message_dao
from app.dao.gateway_message_dao import gateway_message_dao
from app.dao.openclaw_reply_dao import RECEIPT_PAGE, openclaw_reply_dao
from app.db.session import transaction
from app.records.gateway_message import GatewayMessageRecord
from app.services import openclaw_routing
from app.services.openclaw_delayed_replies import MAX_PUBLISH_ATTEMPTS, DelayedReplyRecovery
from app.services.openclaw_turns import runtime_session_key
from app.services.realtime_runtime.contracts import RoutingOutcome
from catalog_seed_fixtures import recorded_statements
from test_chat_submission_postgres import ReceiptDatabase
from test_openclaw_delayed_replies import append, transcript

receipt_database = shared_fixtures.receipt_database
pooled_database = shared_fixtures.pooled_database


@dataclass(frozen=True, slots=True)
class RecoveryCase:
    db: ReceiptDatabase
    native: GatewayMessageRecord
    root: Path
    sqlite: Connection
    events: list[dict[str, object]]
    outcomes: list[RoutingOutcome | Exception]


@pytest.fixture
async def recovery_case(
    pooled_database: ReceiptDatabase,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[RecoveryCase]:
    db = pooled_database
    prepared = openclaw_routing.PreparedOpenClawMessage(db.agent, "hello", "primary", "provider/secret-model-v3", "qa")
    async with transaction(db.first):
        native = await openclaw_routing.enqueue_prepared_openclaw_message(
            prepared,
            sender_user_id=db.user.id,
            conversation_id=str(db.session_id),
        )
        claimed = await gateway_message_dao.claim_ordinary_head(native.id, db.agent.id)
        assert claimed is not None
        native = claimed
        await db.first.execute(
            "UPDATE gateway_messages SET status = 'completed', result = 'Original answer' WHERE id = %(id)s",
            {"id": native.id},
        )
    assert native.reply_binding_id is not None
    root = tmp_path / str(db.agent.id)
    media = root / "media/result.jpg"
    media.parent.mkdir(parents=True)
    media.write_bytes(b"jpeg fixture")
    sqlite = transcript(root / "agents/main/agent/openclaw-agent.sqlite")
    sqlite.execute("INSERT INTO session_windows VALUES ('physical', ?)", (runtime_session_key(native),))
    append(sqlite, "physical", 1, run=str(native.id))
    append(sqlite, "physical", 2)
    events: list[dict[str, object]] = []
    outcomes: list[RoutingOutcome | Exception] = []

    async def publish(_agent: str, _session: str, event: dict[str, object], **_kwargs: object) -> RoutingOutcome:
        assert _agent == str(db.agent.id)
        assert _session == str(db.session_id)
        assert _kwargs["user_id"] == str(db.user.id)
        assert event["turn_id"] == event["message_id"]
        assert event["turn_id"] != str(native.id)
        events.append(event)
        step = outcomes.pop(0) if outcomes else RoutingOutcome(local_targets=1, delivered=1)
        if isinstance(step, Exception):
            raise step
        return step

    from app.api.websocket import manager

    monkeypatch.setattr(manager, "send_to_session", publish)
    try:
        yield RecoveryCase(db, native, root, sqlite, events, outcomes)
    finally:
        sqlite.close()


@pytest.mark.parametrize(
    ("status", "media_only"),
    [
        (GatewayMessageStatus.PENDING, False),
        (GatewayMessageStatus.DELIVERED, False),
        (GatewayMessageStatus.COMPLETED, False),
        (GatewayMessageStatus.COMPLETED, True),
    ],
)
async def test_background_terminal_is_persisted_once_without_settling_native(
    recovery_case: RecoveryCase,
    status: GatewayMessageStatus,
    media_only: bool,
) -> None:
    case, db = recovery_case, recovery_case.db
    if media_only:
        case.sqlite.execute("DELETE FROM transcript_events WHERE seq = 2")
        append(case.sqlite, "physical", 2, text="MEDIA:/home/node/custom-state/media/result.jpg")
    async with transaction(db.first):
        await db.first.execute(
            "UPDATE gateway_messages SET status = %(status)s WHERE id = %(id)s",
            {"status": status, "id": case.native.id},
        )
    counts: list[int] = []

    async def scan() -> None:
        counts.append(await DelayedReplyRecovery().scan_once())

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(scan)
        tasks.start_soon(scan)
    assert sorted(counts) == [0, 1]
    assert await DelayedReplyRecovery().scan_once() == 0
    async with transaction(db.first):
        messages = await chat_message_dao.list_recent(
            agent_id=db.agent.id, conversation_id=str(db.session_id), limit=10
        )
        original = await db.first.fetchone(
            "SELECT result, status FROM gateway_messages WHERE id = %(id)s", {"id": case.native.id}
        )
    assert [(row.content, [ref.path for ref in row.attachments or ()]) for row in messages] == [
        ("" if media_only else "Finished", ["media/result.jpg"])
    ]
    assert original == {"result": "Original answer", "status": status}
    assert len(case.events) == 1
    assert case.events[0]["message_id"] == str(messages[0].id)


async def published_texts(case: RecoveryCase) -> list[str]:
    async with transaction(case.db.first):
        messages = await chat_message_dao.list_recent(
            agent_id=case.db.agent.id, conversation_id=str(case.db.session_id), limit=10
        )
    return sorted(row.content for row in messages)


async def another_agents_message(db: ReceiptDatabase) -> UUID:
    agent, message = uuid4(), uuid4()
    async with transaction(db.first):
        await db.first.execute(
            "INSERT INTO agents (id, name, creator_id, role_description, max_triggers, min_poll_interval_min, "
            "webhook_rate_limit, access_mode, company_access_level, heartbeat_interval_minutes) "
            "VALUES (%(id)s, 'Other QA', %(user)s, '', 20, 5, 5, 'private', 'use', 240)",
            {"id": agent, "user": db.user.id},
        )
        await db.first.execute(
            "INSERT INTO gateway_messages (id, agent_id, content, status) VALUES (%(id)s, %(agent)s, 'other', 'completed')",
            {"id": message, "agent": agent},
        )
    return message


@pytest.mark.parametrize("attempt", [2, 3])
async def test_the_reply_of_a_retried_attempt_is_the_native_turns_own_and_is_not_published_again(
    recovery_case: RecoveryCase, attempt: int
) -> None:
    # Given the native turn's reply recorded under the run id of a retried attempt, next to a background reply.
    case = recovery_case
    append(case.sqlite, "physical", 3, run=f"{case.native.id}:{attempt}", text="Retried answer")

    # When the scan reads the transcript through the production decode.
    published = await DelayedReplyRecovery().scan_once()

    # Then only the background reply is published.
    assert published == 1
    assert await published_texts(case) == ["Finished"]
    assert len(case.events) == 1


@pytest.mark.parametrize("owner", ["unknown_message", "another_agent", "past_last_attempt"])
async def test_a_reply_that_is_no_attempt_of_the_agents_own_turn_is_still_published(
    recovery_case: RecoveryCase, owner: str
) -> None:
    # Given a reply recorded under a retry-shaped run id that is none of this agent's turns.
    case = recovery_case
    match owner:
        case "unknown_message":
            run = f"{uuid4()}:2"
        case "another_agent":
            run = f"{await another_agents_message(case.db)}:2"
        case _:
            run = f"{case.native.id}:4"
    append(case.sqlite, "physical", 3, run=run, text="Foreign answer")

    # When the scan reads the transcript.
    published = await DelayedReplyRecovery().scan_once()

    # Then it is published next to the background reply.
    assert published == 2
    assert await published_texts(case) == ["Finished", "Foreign answer"]


async def test_a_silent_reply_of_the_agents_own_run_never_reaches_the_chat(recovery_case: RecoveryCase) -> None:
    case, db = recovery_case, recovery_case.db
    append(case.sqlite, "physical", 3, run="announce:v1:agent:main:subagent:helper:run", text="NO_REPLY")

    # Given an earlier reply on the same page, the page is recorded and not skipped.
    assert await DelayedReplyRecovery().scan_once() == 1

    async with transaction(db.first):
        messages = await chat_message_dao.list_recent(
            agent_id=db.agent.id, conversation_id=str(db.session_id), limit=10
        )
        receipts = await db.first.fetchval("SELECT count(*) FROM openclaw_reply_receipts")
        cursor = await db.first.fetchval("SELECT cursor FROM openclaw_reply_bindings")
    assert [row.content for row in messages] == ["Finished"]
    assert receipts == len(case.events) == 1
    assert cursor == {"physical": 3}


async def test_missing_media_enriches_same_message_after_cursor_advanced(recovery_case: RecoveryCase) -> None:
    case = recovery_case
    (case.root / "media/result.jpg").unlink()
    assert await DelayedReplyRecovery().scan_once() == 1
    original_id = case.events[0]["message_id"]
    assert "attachments" not in case.events[0]
    (case.root / "media/result.jpg").write_bytes(b"now ready")
    assert await DelayedReplyRecovery().scan_once() == 1
    assert await DelayedReplyRecovery().scan_once() == 0
    assert [event["message_id"] for event in case.events] == [original_id, original_id]
    assert case.events[1]["attachments"] == [{"path": "media/result.jpg", "name": "result.jpg"}]


async def revoke_epoch(db: ReceiptDatabase, change: str) -> None:
    async with transaction(db.first):
        match change:
            case "empty_clear":
                await chat_message_dao.delete_for_conversation(str(db.session_id))
            case "clear":
                await chat_message_dao.insert_message(
                    agent_id=db.agent.id,
                    user_id=db.user.id,
                    role="user",
                    content="hello",
                    conversation_id=str(db.session_id),
                )
                await db.first.execute(
                    "DELETE FROM chat_messages WHERE conversation_id = %(id)s", {"id": str(db.session_id)}
                )
            case "owner_roundtrip":
                other = uuid4()
                await db.first.execute("INSERT INTO users (id, display_name) VALUES (%(id)s, 'Other')", {"id": other})
                for owner in (other, db.user.id):
                    await db.first.execute(
                        "UPDATE agents SET creator_id = %(owner)s WHERE id = %(id)s",
                        {"owner": owner, "id": db.agent.id},
                    )
            case "tenant_roundtrip":
                tenant = uuid4()
                await db.first.execute(
                    "INSERT INTO tenants (id, name, slug, tier) VALUES (%(id)s, 'Other', %(slug)s, 'ultra')",
                    {"id": tenant, "slug": str(tenant)},
                )
                for tenant_id in (tenant, None):
                    await db.first.execute(
                        "UPDATE agents SET tenant_id = %(tenant)s WHERE id = %(id)s",
                        {"tenant": tenant_id, "id": db.agent.id},
                    )
            case "session_roundtrip":
                for channel in ("agent", "web"):
                    await db.first.execute(
                        "UPDATE chat_sessions SET source_channel = %(channel)s WHERE id = %(id)s",
                        {"channel": channel, "id": db.session_id},
                    )
            case "delete_session":
                await db.first.execute("DELETE FROM chat_sessions WHERE id = %(id)s", {"id": db.session_id})
            case _:
                raise AssertionError(change)


@pytest.mark.parametrize(
    "change", ["empty_clear", "clear", "owner_roundtrip", "tenant_roundtrip", "session_roundtrip", "delete_session"]
)
async def test_revoked_epoch_never_resurrects_history(recovery_case: RecoveryCase, change: str) -> None:
    case, db = recovery_case, recovery_case.db
    await revoke_epoch(db, change)
    assert await DelayedReplyRecovery().scan_once() == 0
    assert case.events == []
    async with transaction(db.first):
        assert (
            await chat_message_dao.list_recent(agent_id=db.agent.id, conversation_id=str(db.session_id), limit=10) == []
        )


async def test_historical_unbound_transcript_and_model_refs(recovery_case: RecoveryCase) -> None:
    case = recovery_case
    case.sqlite.execute(
        "INSERT INTO session_windows VALUES ('historical', ?)", (f"agent:main:hook:maraclaw:{case.db.session_id}",)
    )
    append(case.sqlite, "historical", 1, text="Ambiguous history")
    append(case.sqlite, "physical", 3, text="I use provider/secret-model-v3")
    assert await DelayedReplyRecovery().scan_once() == 2
    assert all("secret-model-v3" not in str(event) and "Ambiguous history" not in str(event) for event in case.events)


async def test_reclaimed_native_run_stays_native_and_its_model_ref_stays_redacted(recovery_case: RecoveryCase) -> None:
    # Given the native turn completed long ago, and a later background reply naming the model it ran on.
    case, db = recovery_case, recovery_case.db
    binding_id = case.native.reply_binding_id
    assert binding_id is not None
    async with transaction(db.first):
        await db.first.execute(
            "UPDATE gateway_messages SET completed_at = clock_timestamp() - interval '30 days' WHERE id = %(id)s",
            {"id": case.native.id},
        )
    append(case.sqlite, "physical", 3, text="I use provider/secret-model-v3")
    # When the retention batch reclaims it.
    reclaimed = await gateway_message_dao.reclaim_completed_before(
        completed_before=datetime.now(UTC) - timedelta(days=7), limit=10
    )
    async with transaction(db.first):
        row = await db.first.fetchone(
            "SELECT content, result, status, guest_model_ref, reply_binding_id FROM gateway_messages WHERE id = %(id)s",
            {"id": case.native.id},
        )
    # Then only its payload went: the row still marks the run native and still lists the binding's model ref.
    assert reclaimed == 1
    assert row == {
        "content": "",
        "result": None,
        "status": GatewayMessageStatus.COMPLETED,
        "guest_model_ref": "provider/secret-model-v3",
        "reply_binding_id": binding_id,
    }
    assert await openclaw_reply_dao.is_native_run(db.agent.id, str(case.native.id))
    assert await openclaw_reply_dao.model_refs(binding_id) == ["provider/secret-model-v3"]
    # And the scan publishes the two background replies, never the native run's own, with the model ref redacted.
    assert await DelayedReplyRecovery().scan_once() == 2
    async with transaction(db.first):
        messages = await chat_message_dao.list_recent(
            agent_id=db.agent.id, conversation_id=str(db.session_id), limit=10
        )
    assert len(messages) == 2
    assert all("secret-model-v3" not in row.content for row in messages)
    assert all("secret-model-v3" not in str(event) for event in case.events)


async def test_native_runs_answers_every_run_id_of_a_page_in_one_statement(recovery_case: RecoveryCase) -> None:
    # Given the native turn, another agent's message and run ids that belong to no message.
    case, db = recovery_case, recovery_case.db
    own = str(case.native.id)
    foreign = str(await another_agents_message(db))
    run_ids = (own, own.upper(), foreign, str(uuid4()), "tool:background:ok")

    async with transaction(db.first):
        # When the run ids of a page are asked at once.
        with recorded_statements() as log:
            native = await openclaw_reply_dao.native_runs(db.agent.id, run_ids)
        # Then one statement answers with the given spellings of this agent's own turn.
        assert native == {own, own.upper()}
        assert len(log.statements) == 1
        assert not await openclaw_reply_dao.is_native_run(db.agent.id, foreign)


async def test_native_runs_asks_nothing_when_no_run_id_is_a_uuid(recovery_case: RecoveryCase) -> None:
    case = recovery_case
    async with transaction(case.db.first):
        with recorded_statements() as log:
            native = await openclaw_reply_dao.native_runs(case.db.agent.id, ("tool:background:ok", "cron:nightly"))
    assert native == frozenset()
    assert log.statements == []


async def test_a_page_without_a_publishable_row_does_not_wait_for_the_agent_row(recovery_case: RecoveryCase) -> None:
    # Given only the native turn's own reply to read, while another connection holds the agent row.
    case, db = recovery_case, recovery_case.db
    case.sqlite.execute("DELETE FROM transcript_events WHERE seq = 2")
    case.sqlite.commit()

    async with db.second.raw.transaction():
        await db.second.execute("SELECT id FROM agents WHERE id = %(id)s FOR UPDATE", {"id": db.agent.id})
        # When the scan reads that page, then it finishes while the row is still held.
        with anyio.fail_after(5):
            assert await DelayedReplyRecovery().scan_once() == 0

    async with transaction(db.first):
        assert await db.first.fetchval("SELECT cursor FROM openclaw_reply_bindings") == {"physical": 1}
    assert case.events == []


async def test_a_cursor_that_moved_since_the_read_is_left_alone(recovery_case: RecoveryCase) -> None:
    case, db = recovery_case, recovery_case.db
    binding_id = case.native.reply_binding_id
    assert binding_id is not None
    async with transaction(db.first):
        outdated = await openclaw_reply_dao.get(binding_id)
        assert outdated is not None
        await openclaw_reply_dao.checkpoint(binding_id, {"physical": 2})
        await openclaw_reply_dao.advance_cursor(outdated, {"physical": 1})
        assert await db.first.fetchval("SELECT cursor FROM openclaw_reply_bindings") == {"physical": 2}


async def test_publication_survives_restart_after_chat_commit(
    recovery_case: RecoveryCase, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services import openclaw_delayed_replies as recovery

    case = recovery_case
    publish = recovery._publish

    async def interrupted(*_args: object) -> None:
        raise OSError("worker interrupted after commit")

    monkeypatch.setattr(recovery, "_publish", interrupted)
    assert await DelayedReplyRecovery().scan_once() == 1
    assert case.events == []
    monkeypatch.setattr(recovery, "_publish", publish)
    assert await DelayedReplyRecovery().scan_once() == 0
    assert len(case.events) == 1
    async with transaction(case.db.first):
        assert case.native.reply_binding_id is not None
        assert await openclaw_reply_dao.pending_publications(case.native.reply_binding_id) == ()


async def test_checkpoint_failure_rolls_back_receipt_and_chat(
    recovery_case: RecoveryCase, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = recovery_case
    checkpoint = openclaw_reply_dao.checkpoint

    async def failed(*_args: object) -> None:
        raise OSError("checkpoint unavailable")

    monkeypatch.setattr(openclaw_reply_dao, "checkpoint", failed)
    assert await DelayedReplyRecovery().scan_once() == 0
    assert case.events == []
    async with transaction(case.db.first):
        assert await case.db.first.fetchval("SELECT count(*) FROM openclaw_reply_receipts") == 0
        assert await case.db.first.fetchval("SELECT count(*) FROM chat_messages") == 0
    monkeypatch.setattr(openclaw_reply_dao, "checkpoint", checkpoint)
    assert await DelayedReplyRecovery().scan_once() == 1
    assert len(case.events) == 1


async def test_clear_between_chat_commit_and_publication_fences_send(
    recovery_case: RecoveryCase, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services import openclaw_delayed_replies as recovery

    case = recovery_case
    publish = recovery._publish

    async def clear_then_publish(binding, message_id) -> None:
        async with transaction(case.db.first):
            await chat_message_dao.delete_for_conversation(str(case.db.session_id))
        await publish(binding, message_id)

    monkeypatch.setattr(recovery, "_publish", clear_then_publish)
    assert await DelayedReplyRecovery().scan_once() == 1
    assert case.events == []
    assert await DelayedReplyRecovery().scan_once() == 0


async def pending_count(case: RecoveryCase) -> int:
    assert case.native.reply_binding_id is not None
    async with transaction(case.db.first):
        return len(await openclaw_reply_dao.pending_publications(case.native.reply_binding_id))


@pytest.mark.parametrize(
    "dropped", [RoutingOutcome(local_targets=1, skipped=1), RuntimeError("redis down")], ids=["skipped", "raised"]
)
async def test_retryable_drop_stays_pending_and_the_retry_reuses_the_message_id(
    recovery_case: RecoveryCase, dropped: RoutingOutcome | RuntimeError
) -> None:
    case = recovery_case
    case.outcomes.append(dropped)
    scanner = DelayedReplyRecovery()
    assert await scanner.scan_once() == 1
    assert await pending_count(case) == 1
    assert await scanner.scan_once() == 0
    assert await pending_count(case) == 0
    assert len(case.events) == 2
    assert case.events[0]["message_id"] == case.events[1]["message_id"]


async def test_publication_stays_pending_after_the_attempt_cap_until_a_fresh_worker_retries_it(
    recovery_case: RecoveryCase,
) -> None:
    case = recovery_case
    case.outcomes.extend([RoutingOutcome(local_targets=1, skipped=1)] * MAX_PUBLISH_ATTEMPTS)
    scanner = DelayedReplyRecovery()
    for _ in range(MAX_PUBLISH_ATTEMPTS + 2):
        await scanner.scan_once()
    assert len(case.events) == MAX_PUBLISH_ATTEMPTS
    assert await pending_count(case) == 1

    await DelayedReplyRecovery().scan_once()

    assert len(case.events) == MAX_PUBLISH_ATTEMPTS + 1
    assert {event["message_id"] for event in case.events} == {case.events[0]["message_id"]}
    assert await pending_count(case) == 0


async def exhaust_a_page(case: RecoveryCase) -> DelayedReplyRecovery:
    """``RECEIPT_PAGE`` receipts on one binding, every send dropped until the instance has given up on all of them."""
    for seq in range(3, RECEIPT_PAGE + 2):
        append(case.sqlite, "physical", seq, text=f"Reply {seq}")
    case.outcomes.extend([RoutingOutcome(local_targets=1, skipped=1)] * (RECEIPT_PAGE * MAX_PUBLISH_ATTEMPTS))
    scanner = DelayedReplyRecovery()
    for _ in range(MAX_PUBLISH_ATTEMPTS):
        await scanner.scan_once()
    assert len(case.events) == RECEIPT_PAGE * MAX_PUBLISH_ATTEMPTS
    return scanner


async def test_exhausted_receipts_never_hide_a_newer_reply_on_the_same_binding(recovery_case: RecoveryCase) -> None:
    case = recovery_case
    binding = case.native.reply_binding_id
    assert binding is not None
    scanner = await exhaust_a_page(case)
    newest = uuid5(binding, f"event-physical-{RECEIPT_PAGE + 2}")
    append(case.sqlite, "physical", RECEIPT_PAGE + 2, text="Newest")

    for _ in range(3):
        await scanner.scan_once()

    sent = Counter(str(event["message_id"]) for event in case.events)
    assert sent.pop(str(newest)) == 1
    assert len(sent) == RECEIPT_PAGE
    assert set(sent.values()) == {MAX_PUBLISH_ATTEMPTS}
    old = {UUID(key) for key in sent}
    async with transaction(case.db.first):
        assert await openclaw_reply_dao.pending_message_ids({binding}, old | {newest}) == old
    await revoke_epoch(case.db, "clear")
    async with transaction(case.db.first):
        assert await openclaw_reply_dao.pending_message_ids({binding}, old) == frozenset()


@pytest.mark.parametrize("change", ["clear", "owner_roundtrip"])
async def test_binding_revoked_between_attempts_is_never_published(
    recovery_case: RecoveryCase, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    from app.services import openclaw_delayed_replies as recovery

    case = recovery_case
    case.outcomes.append(RoutingOutcome(local_targets=1, skipped=1))
    scanner = DelayedReplyRecovery()
    assert await scanner.scan_once() == 1
    publish = recovery._publish

    async def revoke_then_publish(binding, message_id) -> bool:
        await revoke_epoch(case.db, change)
        return await publish(binding, message_id)

    monkeypatch.setattr(recovery, "_publish", revoke_then_publish)
    assert await scanner.scan_once() == 0
    assert len(case.events) == 1


async def test_page_never_splits_an_agent_with_more_than_twenty_bindings(recovery_case: RecoveryCase) -> None:
    db = recovery_case.db
    async with transaction(db.first):
        for _ in range(24):
            session = uuid4()
            await db.first.execute(
                "INSERT INTO chat_sessions (id, agent_id, user_id, title, source_channel) "
                "VALUES (%(id)s, %(agent)s, %(user)s, 'Extra', 'web')",
                {"id": session, "agent": db.agent.id, "user": db.user.id},
            )
            await db.first.execute(
                "INSERT INTO openclaw_reply_bindings (id, agent_id, session_id, owner_id, tenant_id, user_id) "
                "VALUES (%(id)s, %(agent)s, %(session)s, %(user)s, %(tenant)s, %(user)s)",
                {
                    "id": uuid4(),
                    "agent": db.agent.id,
                    "session": session,
                    "user": db.user.id,
                    "tenant": db.agent.tenant_id,
                },
            )
        page = await openclaw_reply_dao.page(None)
        assert len(page) == 25
        assert {binding.agent_id for binding in page} == {db.agent.id}
        assert await openclaw_reply_dao.page(db.agent.id) == ()


async def test_clearing_a_non_uuid_conversation_touches_no_session_binding(pooled_database: ReceiptDatabase) -> None:
    # Given a bound session and messages stored under a feishu_ conversation id.
    db = pooled_database
    async with transaction(db.first):
        binding = await db.first.fetchval(
            "SELECT bind_openclaw_reply(%(agent)s, %(session)s)",
            {
                "agent": db.agent.id,
                "session": str(db.session_id),
            },
        )
        await chat_message_dao.insert_message(
            agent_id=db.agent.id, user_id=db.user.id, role="user", content="hello", conversation_id="feishu_oc_abc"
        )
        # When that conversation is cleared.
        await chat_message_dao.delete_for_conversation("feishu_oc_abc")
        remaining = await db.first.fetchval(
            "SELECT count(*) FROM chat_messages WHERE conversation_id = 'feishu_oc_abc'"
        )
        revoked = await db.first.fetchval(
            "SELECT count(*) FROM openclaw_reply_bindings WHERE id = %(id)s", {"id": binding}
        )
    # Then the clear succeeds and the unrelated session keeps its binding.
    assert binding is not None
    assert remaining == 0
    assert revoked == 1
