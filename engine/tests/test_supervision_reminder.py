from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from tests.health_caller_fakes import install_model_pair
from tests.llm_retry_fakes import install_provider_health, trip

from app.services import supervision_reminder
from app.services.llm.provider_health import Admission, is_unavailable, model_key
from app.services.llm.retry_policy import LLMHTTPError
from app.services.llm.types import LLMResponse
from app.services.supervision_reminder import _is_reminder_due
from im_token_cache_fakes import captured_app_log


def test_reminder_due_returns_false_for_invalid_json_schedule_interval() -> None:
    # Given: a persisted schedule whose interval is not a number
    now = datetime(2026, 7, 17, 9, 0, tzinfo=UTC)
    last_reminded_at = now - timedelta(days=2)

    # When: the reminder evaluator receives the malformed schedule
    is_due = _is_reminder_due('{"freq":"daily","interval":"invalid","time":"09:00"}', last_reminded_at, now)

    # Then: malformed persisted configuration does not crash the scheduler
    assert is_due is False


@pytest.fixture
def warnings(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    monkeypatch.setattr("app.services.agent_context.build_agent_context", AsyncMock(return_value=("", "")))
    logged: list[str] = []
    monkeypatch.setattr(
        supervision_reminder.logger, "warning", lambda message, *args: logged.append(message.format(*args))
    )
    return logged


async def test_reply_is_skipped_without_a_request_while_the_circuit_is_open(monkeypatch, warnings):
    # Given the target agent's only model has an open circuit.
    tracker, _clock = install_provider_health(monkeypatch, threshold=2)
    pair = install_model_pair(monkeypatch, [LLMResponse(content="unused")])
    trip(tracker, pair.primary, failures=2)

    # When a supervision reminder asks it for a reply.
    reply = await supervision_reminder._get_agent_reply(pair.agent, "Please report")

    # Then there is no reply, no client was built, and the skip was logged once.
    assert reply is None
    assert pair.created == []
    assert pair.primary_client.messages_seen == []
    assert len(warnings) == 1
    assert "unavailable" in warnings[0]


async def test_reply_comes_from_the_fallback_while_the_primary_is_open(monkeypatch, warnings):
    # Given an open primary and a healthy fallback.
    tracker, _clock = install_provider_health(monkeypatch, threshold=2)
    pair = install_model_pair(monkeypatch, [LLMResponse(content="unused")], [LLMResponse(content="On it")])
    trip(tracker, pair.primary, failures=2)

    # When the reminder asks the agent for a reply.
    reply = await supervision_reminder._get_agent_reply(pair.agent, "Please report")

    # Then the fallback answered and the primary was never called.
    assert reply == "On it"
    assert pair.created == ["fallback"]
    assert pair.primary_client.messages_seen == []
    assert warnings == []


async def test_retryable_failures_open_the_circuit_for_the_next_reminder(monkeypatch, warnings):
    # Given a provider that answers 503 and a circuit that opens after two failures.
    _tracker, _clock = install_provider_health(monkeypatch, threshold=2)
    down = LLMHTTPError(503, "upstream busy")
    pair = install_model_pair(monkeypatch, [down, down])

    # When three reminders ask for a reply.
    replies = [await supervision_reminder._get_agent_reply(pair.agent, "Please report") for _ in range(3)]

    # Then none got one, and only the first two reached the provider.
    assert replies == [None, None, None]
    assert len(pair.primary_client.messages_seen) == 2
    assert is_unavailable(pair.primary)


async def test_successful_probe_closes_the_circuit(monkeypatch, warnings):
    # Given an open circuit whose cooldown has ended.
    tracker, clock = install_provider_health(monkeypatch, threshold=2)
    pair = install_model_pair(monkeypatch, [LLMResponse(content="probe"), LLMResponse(content="after")])
    key = model_key(pair.primary)
    assert key is not None
    trip(tracker, pair.primary, failures=2)
    clock.advance(30)

    # When the next reminder is admitted as the probe and the provider answers.
    assert await supervision_reminder._get_agent_reply(pair.agent, "Please report") == "probe"

    # Then the circuit is closed and the following reminder goes out like any other.
    assert tracker.admit(key) is Admission.CALL
    assert await supervision_reminder._get_agent_reply(pair.agent, "Please report") == "after"


@pytest.mark.parametrize("target", ["agent", "member"])
async def test_a_reminder_logs_ids_and_never_the_task_the_target_or_the_reply(monkeypatch, target):
    # Given a due task for an agent that replies, or for a member whom Feishu cannot reach.
    task = SimpleNamespace(
        id=uuid4(),
        agent_id=uuid4(),
        title="marker-42 title",
        description=None,
        due_date=None,
        created_at=None,
        remind_schedule="daily",
        supervision_target_name="marker-42 target",
    )
    peer = SimpleNamespace(id=uuid4(), name="marker-42 target") if target == "agent" else None
    member = SimpleNamespace(email="marker-42@example.com", phone=None)
    config = SimpleNamespace(app_id="app", app_secret="secret")
    daos = {
        "task_dao": {"list_active_supervision": [(task, "Writer")], "get": task},
        "task_log_dao": {"latest_for_task": None, "create": None},
        "agent_dao": {"get_by_name": peer, "get": SimpleNamespace(creator_id=uuid4())},
        "participant_dao": {"get_by_type_ref": None},
        "chat_session_dao": {"get_agent_peer_session": SimpleNamespace(id=uuid4()), "update": None},
        "chat_message_dao": {"insert_message": None},
        "org_member_dao": {"find_related_to_agent_by_name": member},
        "channel_config_dao": {"get_for_agent": config},
    }
    for name, answers in daos.items():
        fake = SimpleNamespace(**{method: AsyncMock(return_value=answer) for method, answer in answers.items()})
        monkeypatch.setattr(supervision_reminder, name, fake)
    monkeypatch.setattr(supervision_reminder, "_is_reminder_due", lambda *_: True)
    monkeypatch.setattr(supervision_reminder, "_get_agent_reply", AsyncMock(return_value="marker-42 reply"))
    monkeypatch.setattr("app.services.audit_logger.write_audit_log", AsyncMock())
    monkeypatch.setattr(supervision_reminder, "log_activity", AsyncMock())
    refused = AsyncMock(side_effect=RuntimeError("marker-42 refused"))
    monkeypatch.setattr("app.services.feishu_service.feishu_service.resolve_open_id", refused)
    # When the tick sends it.
    with captured_app_log() as log:
        await supervision_reminder._supervision_tick()
    # Then the lines name the task, and the reply's length or the type of the failure.
    said = "".join(log)
    assert "marker-42" not in said
    assert said.count(str(task.id)) == 3
    assert ("15 characters" in said) is (target == "agent")
    assert ("RuntimeError" in said) is (target == "member")
