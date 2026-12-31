import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from app.records.trigger import AgentTriggerRecord, MessageScan
from app.services.trigger_runtime.dispatch import runtime_execution_payload
from app.services.trigger_runtime.evaluator import evaluate_trigger, is_private_url
from app.services.trigger_runtime.message_watch import (
    MessageCheckFailed,
    MessageMatch,
    MessageMiss,
    MessageOutcome,
    scan_messages,
)
from im_token_cache_fakes import captured_app_log


def test_is_private_url_blocks_unspecified_ipv4():
    # Given
    url = "http://0.0.0.0:8080"

    # When
    result = is_private_url(url)

    # Then
    assert result is True


TENANT = uuid.uuid4()
FOREIGN_TENANT = uuid.uuid4()
MESSAGE_ID = uuid.uuid4()
PARTICIPANT_ID = uuid.uuid4()
USER_ID = uuid.uuid4()
SNAPSHOT = "100:110:104"
NOW = datetime(2026, 11, 5, 12, tzinfo=UTC)
CREATED = NOW - timedelta(days=1)


class _FakeDb:
    """Answers the agent-name lookup from an in-memory agent table and records every statement."""

    def __init__(self, agents: list[dict[str, Any]], tenants: dict[uuid.UUID, uuid.UUID]) -> None:
        self.agents = agents
        self.tenants = tenants
        self.statements: list[tuple[str, dict[str, Any]]] = []

    async def fetchone(self, sql: str, params: dict[str, Any] | None = None) -> dict[str, Any] | None:
        normalized = " ".join(sql.split())
        assert params is not None
        self.statements.append((normalized, params))
        if normalized.startswith("SELECT a.id FROM agents a"):
            assert "JOIN agents ta ON ta.id = %(trigger_agent_id)s" in normalized
            assert "AND a.tenant_id = ta.tenant_id" in normalized
            assert set(params) == {"pattern", "trigger_agent_id"}
            tenant = self.tenants[params["trigger_agent_id"]]
            needle = params["pattern"].strip("%").lower()
            for agent in self.agents:
                if needle in agent["name"].lower() and agent["tenant_id"] == tenant:
                    return {"id": agent["id"]}
            return None
        assert normalized.startswith("SELECT cm.id, cm.content FROM chat_messages cm")
        assert "AND cs.source_channel <> 'trigger'" in normalized
        assert set(params) == {"participant_id", "since", "roles"}
        return {"id": MESSAGE_ID, "content": "Designed the logo"}


class _UserDb:
    """Answers the user-name lookup (a user exists or not) and the message read, recording every statement."""

    def __init__(self, *, user_found: bool) -> None:
        self.user_found = user_found
        self.statements: list[tuple[str, dict[str, Any]]] = []

    async def fetchone(self, sql: str, params: dict[str, Any] | None = None) -> dict[str, Any] | None:
        normalized = " ".join(sql.split())
        assert params is not None
        self.statements.append((normalized, params))
        if normalized.startswith("SELECT u.id FROM users u"):
            return {"id": USER_ID} if self.user_found else None
        assert normalized.startswith("SELECT cm.id, cm.content FROM chat_messages cm")
        return {"id": MESSAGE_ID, "content": "Pat wrote this"}


def _trigger(agent_id: uuid.UUID, config: dict[str, Any] | None = None, **columns: Any) -> AgentTriggerRecord:
    return AgentTriggerRecord(
        id=uuid.uuid4(),
        agent_id=agent_id,
        name="test_trigger",
        type="on_message",
        config={"from_agent_name": "Ray"} if config is None else config,
        created_at=CREATED,
        scan_version=5,
        **columns,
    )


async def _scan(
    trigger: AgentTriggerRecord, db: Any, *, tenant: uuid.UUID | None = None
) -> tuple[MessageOutcome, AsyncMock]:
    @asynccontextmanager
    async def fake_connection_ctx():
        yield db

    participant = AsyncMock(return_value=SimpleNamespace(id=PARTICIPANT_ID))
    with (
        patch("app.services.trigger_runtime.message_watch.connection_ctx", fake_connection_ctx),
        patch("app.services.trigger_runtime.message_watch.participant_dao.get_by_type_ref", participant),
        patch("app.services.trigger_runtime.message_watch.take_snapshot", AsyncMock(return_value=SNAPSHOT)),
        patch(
            "app.services.trigger_runtime.message_watch.agent_dao.get",
            AsyncMock(return_value=SimpleNamespace(tenant_id=tenant)),
        ),
    ):
        return await scan_messages(trigger), participant


@pytest.mark.asyncio
async def test_a_message_from_the_named_agent_matches_and_names_what_was_resolved():
    """Verify the scan finds the chat message of the named agent and keeps what it resolved for the observation."""
    agent_id, source_agent_id = uuid.uuid4(), uuid.uuid4()
    trigger = _trigger(agent_id)
    db = _FakeDb([{"id": source_agent_id, "name": "Ray", "tenant_id": TENANT}], {agent_id: TENANT})

    outcome, participant = await _scan(trigger, db)

    assert outcome == MessageMatch(
        message_id=str(MESSAGE_ID),
        content="Designed the logo",
        matched_from="Ray",
        scan=MessageScan(SNAPSHOT, version=5, watched=(source_agent_id, PARTICIPANT_ID)),
    )
    participant.assert_awaited_once_with("agent", source_agent_id)


@pytest.mark.asyncio
async def test_an_evaluated_match_travels_into_the_queued_execution():
    agent_id = uuid.uuid4()
    trigger = _trigger(agent_id)
    db = _FakeDb([{"id": uuid.uuid4(), "name": "Ray", "tenant_id": TENANT}], {agent_id: TENANT})
    outcome, _ = await _scan(trigger, db)
    assert isinstance(outcome, MessageMatch)

    with patch("app.services.trigger_runtime.evaluator.scan_messages", AsyncMock(return_value=outcome)):
        due = await evaluate_trigger(trigger, NOW)

    assert due is True
    assert trigger.config["_matched_message"] == "Designed the logo"
    assert trigger.config["_matched_message_id"] == str(MESSAGE_ID)
    assert trigger.config["_matched_from"] == "Ray"
    # The id travels into the queued execution, and the scan only in memory, never into the payload
    assert runtime_execution_payload(trigger)["_matched_message_id"] == str(MESSAGE_ID)
    assert trigger.message_scan == outcome.scan
    assert set(runtime_execution_payload(trigger)) == {"_matched_message", "_matched_message_id", "_matched_from"}


@pytest.mark.asyncio
async def test_agent_name_in_another_tenant_is_not_resolved():
    agent_id = uuid.uuid4()
    trigger = _trigger(agent_id)
    db = _FakeDb([{"id": uuid.uuid4(), "name": "Ray", "tenant_id": FOREIGN_TENANT}], {agent_id: TENANT})

    outcome, participant = await _scan(trigger, db)

    assert outcome == MessageMiss(MessageScan(SNAPSHOT, version=5))
    participant.assert_not_awaited()
    assert [sql.split(" FROM ")[0] for sql, _ in db.statements] == ["SELECT a.id"]
    assert "_matched_message_id" not in trigger.config


@pytest.mark.asyncio
async def test_same_named_agent_in_own_tenant_wins_over_another_tenant():
    agent_id, own_agent_id = uuid.uuid4(), uuid.uuid4()
    trigger = _trigger(agent_id)
    db = _FakeDb(
        [
            {"id": uuid.uuid4(), "name": "Ray", "tenant_id": FOREIGN_TENANT},
            {"id": own_agent_id, "name": "Ray", "tenant_id": TENANT},
        ],
        {agent_id: TENANT},
    )

    outcome, participant = await _scan(trigger, db)

    assert isinstance(outcome, MessageMatch)
    assert outcome.scan.watched == (own_agent_id, PARTICIPANT_ID)
    participant.assert_awaited_once_with("agent", own_agent_id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "config",
    [{}, {"from_agent_name": ""}, {"from_agent_name": []}, {"from_agent_name": 7}, {"from_user_name": 3}],
)
async def test_a_watch_that_names_nobody_is_a_completed_miss_that_reads_nothing(config: dict[str, Any]):
    agent_id = uuid.uuid4()
    db = _FakeDb([], {agent_id: TENANT})

    outcome, participant = await _scan(_trigger(agent_id, config), db)

    assert outcome == MessageMiss(MessageScan(SNAPSHOT, version=5))
    assert db.statements == []
    participant.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_list_of_names_watches_its_first_name():
    agent_id = uuid.uuid4()
    db = _FakeDb([{"id": uuid.uuid4(), "name": "Ray", "tenant_id": TENANT}], {agent_id: TENANT})

    outcome, _ = await _scan(_trigger(agent_id, {"from_agent_name": ["Ray", "Sam"]}), db)

    assert isinstance(outcome, MessageMatch)
    assert outcome.matched_from == "Ray"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("columns", "expected"),
    [
        ({}, CREATED),
        ({"last_fired_at": NOW - timedelta(hours=2)}, NOW - timedelta(hours=2)),
        ({"fire_count": 1}, CREATED),
    ],
)
async def test_the_scan_starts_after_the_last_fire_or_the_creation(columns: dict[str, Any], expected: datetime):
    agent_id = uuid.uuid4()
    db = _FakeDb([{"id": uuid.uuid4(), "name": "Ray", "tenant_id": TENANT}], {agent_id: TENANT})

    _ = await _scan(_trigger(agent_id, **columns), db)

    assert db.statements[-1][1]["since"] == expected


@pytest.mark.asyncio
async def test_the_first_fire_counts_from_the_since_timestamp_of_the_config():
    agent_id = uuid.uuid4()
    since = NOW - timedelta(minutes=10)
    db = _FakeDb([{"id": uuid.uuid4(), "name": "Ray", "tenant_id": TENANT}], {agent_id: TENANT})

    _ = await _scan(_trigger(agent_id, {"from_agent_name": "Ray", "_since_ts": since.isoformat()}), db)

    assert db.statements[-1][1]["since"] == since


@pytest.mark.asyncio
async def test_a_user_name_watch_reads_the_messages_its_agent_received():
    db = _UserDb(user_found=True)

    outcome, participant = await _scan(_trigger(uuid.uuid4(), {"from_user_name": ["Pat", "x"]}), db, tenant=TENANT)

    assert outcome == MessageMatch(
        message_id=str(MESSAGE_ID),
        content="Pat wrote this",
        matched_from="Pat",
        scan=MessageScan(SNAPSHOT, version=5, inbox=True),
    )
    participant.assert_not_awaited()
    assert db.statements[0][1] == {"pattern": "%Pat%", "tenant_id": TENANT}
    assert db.statements[1][1]["user_id"] == USER_ID


@pytest.mark.asyncio
async def test_a_user_name_watch_without_that_user_falls_back_to_titles_and_text():
    db = _UserDb(user_found=False)

    outcome, _ = await _scan(_trigger(uuid.uuid4(), {"from_user_name": "Pat"}), db)

    assert isinstance(outcome, MessageMatch)
    assert "cs.title ILIKE %(pattern)s OR cm.content ILIKE %(pattern)s" in db.statements[-1][0]


@pytest.mark.asyncio
async def test_a_failing_read_is_a_failed_check_never_a_miss():
    class Failing:
        async def fetchone(self, sql: str, params: dict[str, Any] | None = None) -> dict[str, Any] | None:
            raise TimeoutError("statement timeout")

    outcome, participant = await _scan(_trigger(uuid.uuid4()), Failing())

    assert outcome == MessageCheckFailed()
    participant.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_failing_participant_lookup_is_a_failed_check():
    agent_id = uuid.uuid4()
    db = _FakeDb([{"id": uuid.uuid4(), "name": "Ray", "tenant_id": TENANT}], {agent_id: TENANT})
    trigger = _trigger(agent_id)

    @asynccontextmanager
    async def fake_connection_ctx():
        yield db

    with (
        patch("app.services.trigger_runtime.message_watch.connection_ctx", fake_connection_ctx),
        patch("app.services.trigger_runtime.message_watch.take_snapshot", AsyncMock(return_value=SNAPSHOT)),
        patch(
            "app.services.trigger_runtime.message_watch.participant_dao.get_by_type_ref",
            AsyncMock(side_effect=ConnectionError("pool closed")),
        ),
        captured_app_log() as log,
    ):
        assert await scan_messages(trigger) == MessageCheckFailed()
    (line,) = log
    assert line.endswith(f"on_message check failed for trigger {trigger.id} of agent {trigger.agent_id}: pool closed\n")
