from __future__ import annotations

import importlib
import uuid
from collections import deque
from types import SimpleNamespace
from typing import override

import pytest

from app.records.org import OrgMemberRecord
from app.services import agent_tools
from app.services.agent_tool_exec import channel_providers
from app.services.agent_tool_exec.delivery_target import DeliveryTarget, delivery_target
from app.services.agent_tool_exec.registry import ToolArguments
from app.services.feishu_service import FeishuAPIError
from im_token_cache_fakes import captured_app_log


class _FeishuSender:
    def __init__(self, responses):
        self._responses = deque(responses)
        self.calls = []

    async def send_message(self, app_id, app_secret, *, receive_id, msg_type, content, receive_id_type):
        self.calls.append((app_id, app_secret, receive_id, msg_type, content, receive_id_type))
        response = self._responses.popleft()
        if isinstance(response, BaseException):
            raise response
        return response


def _message_module():
    return importlib.import_module("app.services.agent_tool_exec.feishu_message")


def _member(**overrides):
    values = {
        "id": uuid.uuid4(),
        "name": "Alice",
        "external_id": "ou_alice",
        "open_id": "ou_alice_open",
        "email": "alice@example.test",
        "phone": "13800000000",
        "status": "active",
        "tenant_id": uuid.uuid4(),
        "user_id": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _relationship(member=None, *, status="active", reason=""):
    mem = member or _member()
    return SimpleNamespace(
        id=uuid.uuid4(),
        agent_id=uuid.uuid4(),
        member_id=mem.id,
        member=mem,
        access_status=status,
        access_status_reason=reason,
    )


def _config():
    return SimpleNamespace(app_id="app-id", app_secret="app-secret")


async def _active_status(relationship, **_kwargs):
    return {
        "access_status": getattr(relationship, "access_status", "active"),
        "access_status_reason": getattr(relationship, "access_status_reason", None),
    }


def _patch_dependencies(
    monkeypatch,
    target,
    *,
    config=None,
    direct_relationship=None,
    named_relationships=None,
    sender: _FeishuSender,
    linked_user: bool = True,
):
    platform_calls = []
    session_calls = []
    message_inserts = []
    session_updates = []

    async def get_channel(**_kwargs):
        return config

    async def get_active_by_feishu(_agent_id, _feishu_id):
        return direct_relationship

    async def list_with_members(_agent_id):
        return list(named_relationships or [])

    async def platform_user(*, org_member, agent_tenant_id=None):
        platform_calls.append((org_member, agent_tenant_id))
        return SimpleNamespace(id=uuid.uuid4()) if linked_user else None

    async def channel_session(**kwargs):
        session_calls.append(kwargs)
        return SimpleNamespace(id=uuid.uuid4(), last_message_at=None)

    async def insert_message(**kwargs):
        message_inserts.append(kwargs)
        return SimpleNamespace(**kwargs)

    async def session_update(*, db_obj, obj_in):
        session_updates.append(obj_in)
        return db_obj

    async def agent_get(_id):
        return SimpleNamespace(tenant_id=uuid.uuid4())

    monkeypatch.setattr(target.channel_config_dao, "get_for_agent", get_channel)
    monkeypatch.setattr(target.agent_relationship_dao, "get_active_for_agent_by_feishu_id", get_active_by_feishu)
    monkeypatch.setattr(target.agent_relationship_dao, "list_for_agent_with_members", list_with_members)
    monkeypatch.setattr(target, "evaluate_human_relationship_status", _active_status)
    monkeypatch.setattr(target, "linked_platform_user", platform_user)
    monkeypatch.setattr(target, "find_or_create_channel_session", channel_session)
    monkeypatch.setattr(target.chat_message_dao, "insert_message", insert_message)
    monkeypatch.setattr(target.chat_session_dao, "update", session_update)
    monkeypatch.setattr(target.agent_dao, "get", agent_get)

    feishu_service_module = importlib.import_module("app.services.feishu_service")
    monkeypatch.setattr(feishu_service_module, "feishu_service", sender)
    return platform_calls, session_calls, message_inserts


async def test_send_feishu_message_requires_message_content() -> None:
    result = await agent_tools._send_feishu_message(uuid.uuid4(), {"member_name": "Alice"})

    assert result == "❌ Please provide message content"


async def test_send_feishu_message_requires_recipient() -> None:
    result = await agent_tools._send_feishu_message(uuid.uuid4(), {"message": "hello"})

    assert result == "❌ Please provide member_name or user_id"


async def test_send_feishu_message_reports_missing_feishu_config(monkeypatch) -> None:
    target = _message_module()
    sender = _FeishuSender([])
    _patch_dependencies(monkeypatch, target, config=None, sender=sender)

    result = await agent_tools._send_feishu_message(uuid.uuid4(), {"member_name": "Alice", "message": "hello"})

    assert result == "❌ This agent has no Feishu channel configured"
    assert sender.calls == []


@pytest.mark.parametrize("use_record", [False, True])
async def test_send_feishu_message_direct_user_id_success_saves_history(
    monkeypatch: pytest.MonkeyPatch, use_record: bool
) -> None:
    target = _message_module()
    sender = _FeishuSender([{"code": 0, "msg": "ok"}])
    member = OrgMemberRecord(id=uuid.uuid4(), name="Alice", external_id="ou_alice") if use_record else _member()
    platform_calls, session_calls, message_inserts = _patch_dependencies(
        monkeypatch,
        target,
        config=_config(),
        direct_relationship=_relationship(member=member),
        sender=sender,
    )

    result = await agent_tools._send_feishu_message(uuid.uuid4(), {"user_id": "ou_direct", "message": "hello"})

    assert result == "✅ 消息已发送（user_id: ou_direct）"
    assert sender.calls[0][2] == "ou_direct"
    assert sender.calls[0][5] == "user_id"
    assert len(platform_calls) == 1
    assert platform_calls[0][0] is member
    assert session_calls[0]["external_conv_id"] == "feishu_p2p_ou_direct"
    assert message_inserts[0]["content"] == "hello"
    assert message_inserts[0]["role"] == "assistant"


async def test_send_feishu_message_direct_user_id_requires_relationship(monkeypatch) -> None:
    target = _message_module()
    sender = _FeishuSender([])
    _patch_dependencies(monkeypatch, target, config=_config(), direct_relationship=None, sender=sender)

    result = await agent_tools._send_feishu_message(uuid.uuid4(), {"user_id": "ou_missing", "message": "hello"})

    assert result == "❌ Recipient is not in your active relationship network"
    assert sender.calls == []


async def test_send_feishu_message_direct_user_id_rejects_inactive_relationship(monkeypatch) -> None:
    target = _message_module()
    relationship = _relationship(status="inactive", reason="paused")
    sender = _FeishuSender([])
    _patch_dependencies(monkeypatch, target, config=_config(), direct_relationship=relationship, sender=sender)

    result = await agent_tools._send_feishu_message(uuid.uuid4(), {"user_id": "ou_inactive", "message": "hello"})

    assert result == "❌ Relationship to recipient is not active (paused)"
    assert sender.calls == []


@pytest.mark.parametrize("use_record", [False, True])
async def test_send_feishu_message_named_member_success_saves_history(
    monkeypatch: pytest.MonkeyPatch, use_record: bool
) -> None:
    target = _message_module()
    sender = _FeishuSender([{"code": 0, "msg": "ok"}])
    member = OrgMemberRecord(id=uuid.uuid4(), name="Alice", external_id="ou_alice") if use_record else _member()
    platform_calls, session_calls, message_inserts = _patch_dependencies(
        monkeypatch,
        target,
        config=_config(),
        named_relationships=[_relationship(member=member)],
        sender=sender,
    )

    result = await agent_tools._send_feishu_message(uuid.uuid4(), {"member_name": "Alice", "message": "hello"})

    assert result == "✅ Successfully sent message to Alice"
    assert sender.calls[0][2] == "ou_alice"
    assert len(platform_calls) == 1
    assert platform_calls[0][0] is member
    assert session_calls[0]["external_conv_id"] == "feishu_p2p_ou_alice"
    assert message_inserts[0]["content"] == "hello"


@pytest.mark.parametrize("by_user_id", [True, False])
async def test_send_feishu_message_to_unlinked_member_sends_without_saving_history(
    monkeypatch: pytest.MonkeyPatch, by_user_id: bool
) -> None:
    target = _message_module()
    sender = _FeishuSender([{"code": 0, "msg": "ok"}])
    member = _member()
    platform_calls, session_calls, message_inserts = _patch_dependencies(
        monkeypatch,
        target,
        config=_config(),
        direct_relationship=_relationship(member=member) if by_user_id else None,
        named_relationships=None if by_user_id else [_relationship(member=member)],
        sender=sender,
        linked_user=False,
    )
    arguments: ToolArguments = (
        {"user_id": "ou_direct", "message": "hello"} if by_user_id else {"member_name": "Alice", "message": "hello"}
    )

    with captured_app_log() as log:
        result = await agent_tools._send_feishu_message(uuid.uuid4(), arguments)

    assert result.startswith("✅")
    assert len(sender.calls) == 1
    assert len(platform_calls) == 1
    assert platform_calls[0][0] is member
    assert session_calls == []
    assert message_inserts == []
    assert any(str(member.id) in line for line in log)
    assert not any("hello" in line for line in log)


async def test_send_feishu_message_feishu_api_error_uses_user_message(monkeypatch) -> None:
    target = _message_module()
    error = FeishuAPIError(stage="send", code=99991663, msg="rate limited", troubleshooter="retry later")
    sender = _FeishuSender([error])
    _patch_dependencies(monkeypatch, target, config=_config(), direct_relationship=_relationship(), sender=sender)

    result = await agent_tools._send_feishu_message(uuid.uuid4(), {"user_id": "ou_direct", "message": "hello"})

    assert result == "❌ 飞书发送失败：rate limited (code 99991663)\nretry later"


async def test_send_feishu_message_provider_nonzero_responses_keep_existing_strings(monkeypatch) -> None:
    target = _message_module()
    sender = _FeishuSender([{"code": 19001, "msg": "bad receive id"}])
    _patch_dependencies(monkeypatch, target, config=_config(), direct_relationship=_relationship(), sender=sender)

    direct_result = await agent_tools._send_feishu_message(uuid.uuid4(), {"user_id": "ou_direct", "message": "hello"})

    assert direct_result == "❌ 发送失败：bad receive id (code 19001)"

    named_sender = _FeishuSender([{"code": 19002, "msg": "permission denied"}])
    _patch_dependencies(
        monkeypatch,
        target,
        config=_config(),
        named_relationships=[_relationship()],
        sender=named_sender,
    )

    named_result = await agent_tools._send_feishu_message(uuid.uuid4(), {"member_name": "Alice", "message": "hello"})

    assert named_result == "发送失败: permission denied (code 19002)"


_REFUSED = FeishuAPIError(
    stage="send", http_status=400, code=99991663, msg="marker-42 is not reachable", troubleshooter="ask marker-42"
)


@pytest.mark.parametrize(
    ("recipient", "related", "external_id", "response", "facts", "answer"),
    [
        ("user_id", True, "marker-42", {"code": 0}, [["session"]], "✅ 消息已发送（user_id: marker-42）"),
        (
            "user_id",
            True,
            "marker-42",
            _REFUSED,
            [["agent", "member", "stage=send http_status=400 code=99991663"]],
            "❌ 飞书发送失败：marker-42 is not reachable (code 99991663)\nask marker-42",
        ),
        (
            "member_name",
            True,
            "marker-42",
            {"code": 0},
            [["agent", "member"], ["session"]],
            "✅ Successfully sent message to marker-42",
        ),
        (
            "member_name",
            True,
            "marker-42",
            {"code": 19002, "msg": "marker-42 is blocked"},
            [["agent", "member"], ["agent", "member", "code=19002"]],
            "发送失败: marker-42 is blocked (code 19002)",
        ),
        (
            "member_name",
            True,
            "marker-42",
            _REFUSED,
            [["agent", "member"], ["agent", "member", "stage=send http_status=400 code=99991663"]],
            "❌ 飞书发送失败：marker-42 is not reachable (code 99991663)\nask marker-42",
        ),
        ("member_name", False, "marker-42", {}, [["agent"]], "❌ marker-42 不是我的关系"),
        (
            "member_name",
            True,
            None,
            {},
            [["agent", "member"], ["agent", "member"]],
            "❌ marker-42 没有关联可用的飞书 user_id",
        ),
    ],
    ids=["id-sent", "id-error", "name-sent", "name-refused", "name-error", "name-unknown", "name-unlinked"],
)
async def test_a_feishu_send_logs_ids_and_codes_and_no_recipient_or_text(
    monkeypatch, recipient, related, external_id, response, facts, answer
) -> None:
    # Given a member whose name, address, phone and message, and a provider whose reply, all carry the marker.
    member = _member(
        name="marker-42",
        external_id=external_id,
        open_id="open-marker-42",
        email="marker-42@example.test",
        phone="phone-marker-42",
    )
    relationship = _relationship(member=member)
    _, _, inserts = _patch_dependencies(
        monkeypatch,
        _message_module(),
        config=_config(),
        direct_relationship=relationship,
        named_relationships=[relationship] if related else [],
        sender=_FeishuSender([response]),
    )
    agent_id = uuid.uuid4()

    # When the agent sends the message.
    with captured_app_log() as log:
        result = await agent_tools._send_feishu_message(agent_id, {recipient: "marker-42", "message": "text marker-42"})

    # Then the log leads to the rows and holds the provider's code, and the answer keeps the texts.
    values = {"agent": agent_id, "member": member.id, "session": inserts[0]["conversation_id"] if inserts else None}
    assert "marker-42" not in "".join(log)
    lines = zip(log, facts, strict=True)
    assert [fact for line, expected in lines for fact in expected if str(values.get(fact, fact)) not in line] == []
    assert result == answer


async def test_send_feishu_registry_handler_uses_extracted_implementation(monkeypatch) -> None:
    from app.services.agent_tool_exec import registry

    target = _message_module()
    calls = []

    async def send_message(agent_id: uuid.UUID, arguments: registry.ToolArguments) -> str:
        calls.append((agent_id, arguments))
        return "sent through extracted module"

    monkeypatch.setattr(target, "_send_feishu_message", send_message)
    handler = registry.resolve("send_feishu_message")
    assert handler is not None
    agent_id = uuid.uuid4()
    arguments: registry.ToolArguments = {"member_name": "Alice", "message": "hello"}

    handler_result = handler(
        arguments=arguments,
        agent_id=agent_id,
        user_id=uuid.uuid4(),
        session_id="session-feishu",
        on_output=None,
    )
    result = handler_result if isinstance(handler_result, str) else await handler_result

    assert result == "sent through extracted module"
    assert calls == [(agent_id, arguments)]


class _OrderedSender(_FeishuSender):
    """A sender that logs each call next to the lease checks of the same send."""

    def __init__(self, responses, events: list[str]) -> None:
        super().__init__(responses)
        self.events = events

    @override
    async def send_message(self, *args, **kwargs):
        self.events.append("send")
        return await super().send_message(*args, **kwargs)


def _fenced(member_id: uuid.UUID, events: list[str], *, lost: bool = False):
    async def check_lease() -> None:
        events.append("lease")
        if lost:
            raise RuntimeError("the execution lease is gone")

    return delivery_target.set(DeliveryTarget("member", member_id, check_lease))


def _same_named_members() -> tuple[OrgMemberRecord, OrgMemberRecord]:
    wrong = OrgMemberRecord(id=uuid.uuid4(), name="Alex", external_id="ou_wrong")
    right = OrgMemberRecord(id=uuid.uuid4(), name="Alex", external_id="ou_right")
    return wrong, right


async def test_a_channel_send_reaches_the_member_it_selected_not_the_first_one_with_the_same_name(monkeypatch) -> None:
    target = _message_module()
    wrong, right = _same_named_members()
    sender = _FeishuSender([{"code": 0, "msg": "ok"}])
    _patch_dependencies(
        monkeypatch,
        target,
        config=_config(),
        named_relationships=[_relationship(member=wrong), _relationship(member=right)],
        sender=sender,
    )

    result = await channel_providers._send_feishu_channel_message(uuid.uuid4(), "Alex", "hello", right)

    assert result == "✅ Successfully sent message to Alex"
    assert [call[2] for call in sender.calls] == ["ou_right"]


async def test_a_fenced_channel_send_checks_the_lease_right_before_the_provider_call(monkeypatch) -> None:
    target = _message_module()
    _, right = _same_named_members()
    events: list[str] = []
    sender = _OrderedSender([{"code": 0, "msg": "ok"}], events)
    _patch_dependencies(
        monkeypatch, target, config=_config(), named_relationships=[_relationship(member=right)], sender=sender
    )

    with _fenced(right.id, events):
        result = await channel_providers._send_feishu_channel_message(uuid.uuid4(), "Alex", "hello", right)

    assert result.startswith("✅")
    assert events == ["lease", "send"]


async def test_a_channel_send_posts_nothing_once_the_lease_is_lost(monkeypatch) -> None:
    target = _message_module()
    _, right = _same_named_members()
    events: list[str] = []
    sender = _OrderedSender([{"code": 0, "msg": "ok"}], events)
    _patch_dependencies(
        monkeypatch, target, config=_config(), named_relationships=[_relationship(member=right)], sender=sender
    )

    with _fenced(right.id, events, lost=True):
        result = await channel_providers._send_feishu_channel_message(uuid.uuid4(), "Alex", "hello", right)

    assert not result.startswith("✅")
    assert events == ["lease"]


async def test_a_fenced_name_lookup_that_lands_on_another_member_sends_nothing(monkeypatch) -> None:
    target = _message_module()
    wrong, right = _same_named_members()
    events: list[str] = []
    sender = _OrderedSender([{"code": 0, "msg": "ok"}], events)
    _patch_dependencies(
        monkeypatch,
        target,
        config=_config(),
        named_relationships=[_relationship(member=wrong), _relationship(member=right)],
        sender=sender,
    )

    with _fenced(right.id, events):
        result = await agent_tools._send_feishu_message(uuid.uuid4(), {"member_name": "Alex", "message": "hello"})

    assert result.startswith("❌")
    assert events == []
