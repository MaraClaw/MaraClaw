"""The series of ``core/work_metrics.py``: model calls, first output, tools, queue ages and snapshot cache reads."""

import asyncio
from collections.abc import Awaitable, Callable, Coroutine, Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import anyio
import pytest
from psycopg import OperationalError
from tests.test_access_cache import FakeRedis as AclRedis
from tests.test_redis_cache import FakeRedis
from tests.test_session_cache import _observation, _user

from app.config import get_settings
from app.core import access_cache, metrics, redis_cache, session_cache, tenant_cache, work_metrics
from app.core.domain.agents import PermissionAccessLevel
from app.core.metrics import Labels
from app.core.row_memo import clear_row_memo
from app.dao.agent_dao import agent_dao
from app.db.errors import DbError
from app.records.gateway_report_delivery import GatewayReportDeliveryRecord
from app.records.llm import LLMModelRecord
from app.records.organization_plan import OrganizationPlanId
from app.records.tenant import TenantRecord
from app.records.user import UserRecord
from app.services import (
    activity_logger,
    agent_tools,
    auth_email_worker,
    broadcast_email_worker,
    gateway_report_relay as relay,
    invitation_email_worker,
    organization_admission_email_worker,
    queue_age,
)
from app.services.agent_tool_exec import mcp_tools, registry, tool_categories
from app.services.agent_tool_exec.dispatcher import _execute_tool_direct
from app.services.autonomy_service import autonomy_service
from app.services.gateway_report_slots import DeliverySlots
from app.services.llm.finish import FINISH_TOOL_NAME
from app.services.llm.provider_health import ProviderUnavailableError, guarded
from app.services.llm.retry_policy import LLMHTTPError
from llm_retry_fakes import (
    ANTHROPIC,
    GEMINI,
    OPENAI_COMPATIBLE,
    OPENAI_RESPONSES_STREAM_ONLY,
    STREAM_READ_PARAMS,
    FakeClock,
    Mode,
    ProviderCase,
    ScriptedHttpClient,
    ScriptedResponse,
    call_provider,
    health_model,
    install_provider_health,
    trip,
)
from work_metrics_fixtures import SignalingDue, fresh_work_metrics, labels, samples

CALL = "maraclaw_model_call_duration_seconds"
FIRST = "maraclaw_model_first_output_seconds"
TOOL = "maraclaw_tool_duration_seconds"
AGE = "maraclaw_queue_oldest_due_age_seconds"
READS = "maraclaw_snapshot_cache_reads_total"


@pytest.fixture(autouse=True)
def due(monkeypatch: pytest.MonkeyPatch) -> SignalingDue:
    return fresh_work_metrics(monkeypatch)


def _model(monkeypatch: pytest.MonkeyPatch, *, row_id: bool, provider: str = "openai") -> LLMModelRecord:
    model = health_model(provider=provider)
    if not row_id:
        monkeypatch.setattr(model, "id", None)
    return model


def _answering(reply: str) -> Callable[[], Awaitable[str]]:
    async def call() -> str:
        return reply

    return call


def _failing(failure: BaseException) -> Callable[[], Awaitable[str]]:
    async def call() -> str:
        raise failure

    return call


ROW_IDS = pytest.mark.parametrize("row_id", [True, False], ids=["row", "no-row"])


@ROW_IDS
async def test_a_guarded_call_is_observed_once(monkeypatch: pytest.MonkeyPatch, row_id: bool) -> None:
    install_provider_health(monkeypatch)

    assert await guarded(_model(monkeypatch, row_id=row_id), _answering("hi")) == "hi"

    assert samples(f"{CALL}_count") == {labels(provider="openai", outcome="ok"): 1}


@ROW_IDS
@pytest.mark.parametrize(
    ("failure", "outcome"),
    [
        (LLMHTTPError(503, "busy"), "retryable"),
        (LLMHTTPError(401, "bad key"), "rejected"),
        (RuntimeError("parser broke"), "error"),
        (asyncio.CancelledError(), "cancelled"),
    ],
    ids=["retryable", "rejected", "error", "cancelled"],
)
async def test_a_failed_guarded_call_is_observed_once_under_its_outcome(
    monkeypatch: pytest.MonkeyPatch, row_id: bool, failure: BaseException, outcome: str
) -> None:
    install_provider_health(monkeypatch)

    with pytest.raises(type(failure)):
        _ = await guarded(_model(monkeypatch, row_id=row_id), _failing(failure))

    assert samples(f"{CALL}_count") == {labels(provider="openai", outcome=outcome): 1}


async def test_a_call_refused_by_an_open_circuit_is_not_observed(monkeypatch: pytest.MonkeyPatch) -> None:
    tracker, _clock = install_provider_health(monkeypatch)
    model = health_model()
    trip(tracker, model)

    with pytest.raises(ProviderUnavailableError):
        _ = await guarded(model, _answering("never sent"))

    assert samples(f"{CALL}_count") == {}


@pytest.mark.parametrize(("provider", "label"), [("openai", "openai"), ("XAI", "grok"), ("my-own-lab", "other")])
async def test_the_provider_label_is_the_registered_provider_or_other(
    monkeypatch: pytest.MonkeyPatch, provider: str, label: str
) -> None:
    install_provider_health(monkeypatch)

    _ = await guarded(health_model(provider=provider), _answering("hi"))

    assert samples(f"{CALL}_count") == {labels(provider=label, outcome="ok"): 1}


@pytest.mark.parametrize(("case", "mode"), STREAM_READ_PARAMS)
async def test_every_streamed_read_records_one_first_output_without_callbacks(
    monkeypatch: pytest.MonkeyPatch, case: ProviderCase, mode: Mode
) -> None:
    install_provider_health(monkeypatch)
    http = ScriptedHttpClient(case.ok())

    response = await guarded(health_model(), lambda: call_provider(monkeypatch, case, mode, http))

    assert response.content == "Hello"
    assert samples(f"{FIRST}_count") == {labels(provider="openai"): 1}


_OPENAI_STOP = ('data: {"choices":[{"delta":{},"finish_reason":"stop"}]}', "data: [DONE]")
_CODEX_DONE = 'data: {"type":"response.completed","response":{"model":"gpt-codex","output":[]}}'


@pytest.mark.parametrize(
    ("case", "lines", "recorded"),
    [
        pytest.param(
            OPENAI_COMPATIBLE,
            ('data: {"choices":[{"delta":{"reasoning_content":"hm"}}]}', *_OPENAI_STOP),
            1,
            id="openai-reasoning",
        ),
        pytest.param(
            OPENAI_COMPATIBLE,
            (
                (
                    'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"c1","type":"function",'
                    '"function":{"name":"ping","arguments":"{}"}}]}}]}'
                ),
                *_OPENAI_STOP,
            ),
            1,
            id="openai-tool-call",
        ),
        pytest.param(
            OPENAI_COMPATIBLE,
            ('data: {"choices":[{"delta":{"content":"<think>hm"}}]}', *_OPENAI_STOP),
            1,
            id="openai-inline-think",
        ),
        pytest.param(
            OPENAI_COMPATIBLE,
            ('data: {"choices":[{"delta":{"role":"assistant","content":""}}]}', *_OPENAI_STOP),
            0,
            id="openai-role-only",
        ),
        pytest.param(
            ANTHROPIC,
            (
                "event: content_block_start",
                'data: {"index":0,"content_block":{"type":"tool_use","id":"t1","name":"ping","input":{}}}',
                "event: message_stop",
                "data: {}",
            ),
            1,
            id="anthropic-block-start",
        ),
        pytest.param(
            ANTHROPIC,
            ("event: message_start", 'data: {"message":{"model":"claude-test"}}', "event: message_stop", "data: {}"),
            0,
            id="anthropic-message-start-only",
        ),
        pytest.param(
            GEMINI,
            (
                (
                    'data: {"candidates":[{"content":{"parts":[{"functionCall":{"name":"ping","args":{}}}]},'
                    '"finishReason":"STOP"}]}'
                ),
            ),
            1,
            id="gemini-function-call",
        ),
        pytest.param(
            OPENAI_RESPONSES_STREAM_ONLY,
            (
                (
                    'data: {"type":"response.output_item.done","output_index":0,"item":{"type":"function_call",'
                    '"call_id":"c1","name":"ping","arguments":"{}"}}'
                ),
                _CODEX_DONE,
            ),
            1,
            id="responses-item-done",
        ),
        pytest.param(
            OPENAI_RESPONSES_STREAM_ONLY,
            ('data: {"type":"response.reasoning_summary_text.delta","delta":"hm"}', _CODEX_DONE),
            1,
            id="responses-reasoning-delta",
        ),
    ],
)
async def test_only_text_reasoning_or_a_tool_call_counts_as_first_output(
    monkeypatch: pytest.MonkeyPatch, case: ProviderCase, lines: tuple[str, ...], recorded: int
) -> None:
    install_provider_health(monkeypatch)
    http = ScriptedHttpClient(ScriptedResponse(lines=lines))

    _ = await guarded(health_model(), lambda: call_provider(monkeypatch, case, "stream", http))

    assert samples(f"{FIRST}_count") == ({labels(provider="openai"): 1} if recorded else {})


async def test_first_output_is_timed_from_the_call_start_and_only_once(monkeypatch: pytest.MonkeyPatch) -> None:
    install_provider_health(monkeypatch)
    clock = FakeClock()
    monkeypatch.setattr(work_metrics, "monotonic", clock)

    async def call() -> str:
        clock.advance(2)
        work_metrics.mark_first_output()
        clock.advance(698)
        work_metrics.mark_first_output()
        return "done"

    _ = await guarded(health_model(), call)
    work_metrics.mark_first_output()

    assert samples(f"{FIRST}_count") == {labels(provider="openai"): 1}
    assert samples(f"{FIRST}_sum") == {labels(provider="openai"): 2.0}
    assert samples(f"{CALL}_sum") == {labels(provider="openai", outcome="ok"): 700.0}
    buckets = samples(f"{CALL}_bucket")
    assert buckets[labels(provider="openai", outcome="ok", le="600")] == 0
    assert buckets[labels(provider="openai", outcome="ok", le="900")] == 1


@pytest.fixture
def dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_tenant(_agent_id: object) -> None:
        return None

    monkeypatch.setattr(agent_tools, "_get_agent_tenant_id", no_tenant)
    monkeypatch.setattr(activity_logger, "log_activity", AsyncMock())


def _handles(monkeypatch: pytest.MonkeyPatch, reply: str | BaseException) -> None:
    async def handler(**_kwargs: object) -> str:
        if isinstance(reply, str):
            return reply
        raise reply

    monkeypatch.setattr(agent_tools, "resolve_tool_handler", lambda _name: handler)


async def _execute(name: str = "search_files") -> str:
    return await agent_tools.execute_tool(name, {"path": "workspace"}, uuid4(), uuid4())


@pytest.mark.usefixtures("dispatch")
@pytest.mark.parametrize("reply", ["3 matches", "Missing required argument 'path'", "File not found: a.txt"])
async def test_a_tool_run_that_answers_is_ok(monkeypatch: pytest.MonkeyPatch, reply: str) -> None:
    _handles(monkeypatch, reply)

    assert await _execute() == reply

    assert samples(f"{TOOL}_count") == {labels(category="files", outcome="ok"): 1}
    assert "search_files" not in metrics.render_metrics(work_metrics.metric_families())


@pytest.mark.usefixtures("dispatch")
@pytest.mark.parametrize(
    "reply",
    [
        "\u274c Not allowed",
        "Error: boom",
        "Permission denied: no",
        "Failed: nothing sent",
        "Failed to send",
        "Read failed: gone",
        "Search failed: gone",
        "Document read failed: gone",
        "Unknown tool: ping",
        "MCP tool execution blocked: policy",
    ],
)
async def test_a_reply_that_opens_like_a_failure_is_failed(monkeypatch: pytest.MonkeyPatch, reply: str) -> None:
    _handles(monkeypatch, reply)

    assert await _execute() == reply

    assert samples(f"{TOOL}_count") == {labels(category="files", outcome="failed"): 1}


@pytest.mark.usefixtures("dispatch")
async def test_a_handler_that_raises_is_an_error_with_the_same_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    _handles(monkeypatch, RuntimeError("boom"))

    assert await _execute() == "Tool execution error (search_files): RuntimeError: boom"

    assert samples(f"{TOOL}_count") == {labels(category="files", outcome="error"): 1}


@pytest.mark.usefixtures("dispatch")
async def test_a_cancelled_tool_run_is_cancelled(monkeypatch: pytest.MonkeyPatch) -> None:
    _handles(monkeypatch, asyncio.CancelledError())

    with pytest.raises(asyncio.CancelledError):
        _ = await _execute()

    assert samples(f"{TOOL}_count") == {labels(category="files", outcome="cancelled"): 1}


@pytest.mark.usefixtures("dispatch")
async def test_a_name_without_a_handler_is_counted_as_mcp(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_tools, "resolve_tool_handler", lambda _name: None)
    monkeypatch.setattr(mcp_tools, "_execute_mcp_tool", AsyncMock(return_value="found"))

    assert await _execute("acme_server__lookup") == "found"

    assert samples(f"{TOOL}_count") == {labels(category="mcp", outcome="ok"): 1}
    assert "acme_server__lookup" not in metrics.render_metrics(work_metrics.metric_families())


@pytest.mark.usefixtures("dispatch")
async def test_approval_checks_and_activity_logging_are_not_timed(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = FakeClock()
    monkeypatch.setattr(work_metrics, "monotonic", clock)

    async def find_agent(_agent_id: object) -> object:
        clock.advance(100)
        return object()

    async def allow(*_args: object, **_kwargs: object) -> dict[str, object]:
        clock.advance(100)
        return {"allowed": True}

    async def handler(**_kwargs: object) -> str:
        clock.advance(2)
        return "written"

    async def log_activity(*_args: object, **_kwargs: object) -> None:
        clock.advance(100)

    monkeypatch.setattr(agent_dao, "get", find_agent)
    monkeypatch.setattr(autonomy_service, "check_and_enforce", allow)
    monkeypatch.setattr(agent_tools, "resolve_tool_handler", lambda _name: handler)
    monkeypatch.setattr(activity_logger, "log_activity", log_activity)

    assert await _execute("write_file") == "written"

    assert samples(f"{TOOL}_sum") == {labels(category="files", outcome="ok"): 2.0}


@pytest.mark.usefixtures("dispatch")
async def test_finish_and_a_refused_action_run_no_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_dao, "get", AsyncMock(return_value=object()))
    monkeypatch.setattr(
        autonomy_service, "check_and_enforce", AsyncMock(return_value={"allowed": False, "level": "L2"})
    )

    assert await agent_tools.execute_tool(FINISH_TOOL_NAME, {"content": "bye"}, uuid4(), uuid4()) == "bye"
    assert (await _execute("write_file")).startswith("\u274c Action denied")

    assert samples(f"{TOOL}_count") == {}


@pytest.mark.usefixtures("dispatch")
@pytest.mark.parametrize(
    ("reply", "outcome", "returned"),
    [
        ("written", "ok", "written"),
        ("\u274c refused", "failed", "\u274c refused"),
        (RuntimeError("boom"), "error", "Error executing write_file: boom"),
    ],
    ids=["ok", "failed", "error"],
)
async def test_a_post_approval_run_is_observed_once(
    monkeypatch: pytest.MonkeyPatch, reply: str | Exception, outcome: str, returned: str
) -> None:
    mutation = AsyncMock(side_effect=reply if isinstance(reply, Exception) else None, return_value=reply)
    monkeypatch.setattr(agent_tools, "_execute_workspace_mutation", mutation)

    assert await _execute_tool_direct("write_file", {}, uuid4()) == returned

    assert samples(f"{TOOL}_count") == {labels(category="files", outcome=outcome): 1}


@pytest.mark.usefixtures("dispatch")
async def test_a_tool_without_post_approval_execution_is_failed() -> None:
    reply = await _execute_tool_direct("list_files", {}, uuid4())

    assert reply == "Tool list_files does not support post-approval execution"
    assert samples(f"{TOOL}_count") == {labels(category="files", outcome="failed"): 1}


def test_the_category_map_holds_exactly_the_registered_tools() -> None:
    assert set(tool_categories.TOOL_CATEGORIES) == set(registry.TOOL_HANDLERS)


@pytest.mark.parametrize(
    ("prefix", "category"),
    [
        ("feishu_", "feishu"),
        ("bitable_", "feishu"),
        ("generate_image_", "images"),
        ("convert_", "documents"),
        ("clawbook_", "clawbook"),
        ("vercel_", "deploy"),
        ("board_", "boards"),
    ],
)
def test_every_tool_of_a_family_is_in_its_category(prefix: str, category: str) -> None:
    names = [name for name in registry.TOOL_HANDLERS if name.startswith(prefix)]

    assert names
    assert {tool_categories.tool_category(name, registered=True) for name in names} == {category}


@pytest.mark.parametrize(
    ("name", "category"),
    [
        ("edit_file", "files"),
        ("read_document", "files"),
        ("find_files", "files"),
        ("upsert_focus_item", "planning"),
        ("set_trigger", "planning"),
        ("manage_tasks", "planning"),
        ("send_message_to_agent", "messaging"),
        ("find_colleagues", "messaging"),
        ("read_emails", "messaging"),
        ("send_feishu_message", "feishu"),
        ("read_webpage", "web"),
        ("search_x", "web"),
        ("execute_code_e2b", "code"),
        ("upload_image", "images"),
        ("collect_okr_progress", "okr"),
        ("upsert_member_daily_report", "okr"),
        ("neon_create_database", "deploy"),
        ("list_published_pages", "deploy"),
        ("import_mcp_server", "extensions"),
        ("install_skill", "extensions"),
    ],
)
def test_a_named_tool_is_in_its_category(name: str, category: str) -> None:
    assert tool_categories.tool_category(name, registered=True) == category


def test_unmapped_names_fall_back_to_mcp_or_other() -> None:
    assert tool_categories.tool_category("read_file", registered=False) == "mcp"
    assert tool_categories.tool_category("brand_new_tool", registered=True) == "other"


def _with_token(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = get_settings().model_copy(update={"METRICS_TOKEN": "scrape-token"})
    monkeypatch.setattr(queue_age, "get_settings", lambda: settings)


def test_the_age_is_computed_at_scrape_time(monkeypatch: pytest.MonkeyPatch) -> None:
    now = datetime(2026, 12, 24, 9, 0, tzinfo=UTC)
    clock = [now]
    monkeypatch.setattr(work_metrics, "utc_now", lambda: clock[0])
    work_metrics.record_oldest_due("auth_email", now - timedelta(seconds=30))
    work_metrics.record_oldest_due("document_ocr", now + timedelta(seconds=30))
    work_metrics.record_oldest_due("board_dispatch", None)

    first = samples(AGE)
    clock[0] = now + timedelta(seconds=45)
    second = samples(AGE)

    assert first == {
        labels(queue="auth_email"): 30.0,
        labels(queue="document_ocr"): 0.0,
        labels(queue="board_dispatch"): 0.0,
    }
    assert second[labels(queue="auth_email")] == 75.0
    assert second[labels(queue="document_ocr")] == 15.0


async def test_an_empty_claim_records_no_backlog_without_a_query(monkeypatch: pytest.MonkeyPatch) -> None:
    _with_token(monkeypatch)
    read = AsyncMock()

    await queue_age.publish_queue_age("auth_email", 0, read)

    assert samples(AGE) == {labels(queue="auth_email"): 0.0}
    read.assert_not_awaited()


async def test_without_a_metrics_token_nothing_is_read_or_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = get_settings().model_copy(update={"METRICS_TOKEN": ""})
    monkeypatch.setattr(queue_age, "get_settings", lambda: settings)
    read = AsyncMock()

    await queue_age.publish_queue_age("auth_email", 1, read)
    await queue_age.publish_queue_age("auth_email", 0, read)

    assert samples(AGE) == {}
    read.assert_not_awaited()


@pytest.mark.parametrize(
    "error", [DbError("down"), OperationalError("gone"), OSError("reset")], ids=["db", "psycopg", "os"]
)
async def test_a_failed_age_query_is_logged_and_keeps_the_last_value(
    monkeypatch: pytest.MonkeyPatch, due: SignalingDue, error: Exception
) -> None:
    _with_token(monkeypatch)
    last = datetime.now(UTC) - timedelta(seconds=60)
    work_metrics.record_oldest_due("document_ocr", last)
    warnings: list[str] = []
    monkeypatch.setattr(
        queue_age,
        "logger",
        SimpleNamespace(warning=lambda message, *args: warnings.append(str(message).format(*args))),
    )

    await queue_age.publish_queue_age("document_ocr", 1, AsyncMock(side_effect=error))

    assert due == {"document_ocr": last}
    assert len(warnings) == 1
    assert "document_ocr" in warnings[0]
    assert type(error).__name__ in warnings[0]


type Run = Callable[[], Coroutine[object, object, None]]
type MailWorker = Callable[[pytest.MonkeyPatch, Callable[[object], Awaitable[None]]], Run]


async def _blocked_read(**_kwargs: object) -> datetime | None:
    _ = await anyio.Event().wait()
    return None


def _auth_mail(monkeypatch: pytest.MonkeyPatch, send: Callable[[object], Awaitable[None]]) -> Run:
    monkeypatch.setattr(auth_email_worker.emails, "claim_batch", AsyncMock(return_value=[object()]))
    monkeypatch.setattr(auth_email_worker.emails, "oldest_due", _blocked_read)
    monkeypatch.setattr(auth_email_worker, "deliver", send)
    return auth_email_worker.start_auth_email_worker


def _broadcast_mail(monkeypatch: pytest.MonkeyPatch, send: Callable[[object], Awaitable[None]]) -> Run:
    store = broadcast_email_worker.broadcast_email_dao
    monkeypatch.setattr(store, "purge_settled", AsyncMock(return_value=0))
    monkeypatch.setattr(store, "claim_batch", AsyncMock(return_value=[object()]))
    monkeypatch.setattr(store, "oldest_due", _blocked_read)
    monkeypatch.setattr(broadcast_email_worker, "_deliver", send)
    return broadcast_email_worker.start_broadcast_email_worker


def _admission_mail(monkeypatch: pytest.MonkeyPatch, send: Callable[[object], Awaitable[None]]) -> Run:
    store = organization_admission_email_worker.emails
    monkeypatch.setattr(store, "claim_batch", AsyncMock(return_value=[object()]))
    monkeypatch.setattr(store, "oldest_due", _blocked_read)
    monkeypatch.setattr(organization_admission_email_worker, "deliver", send)
    return organization_admission_email_worker.start_organization_admission_email_worker


def _invitation_mail(monkeypatch: pytest.MonkeyPatch, send: Callable[[object], Awaitable[None]]) -> Run:
    monkeypatch.setattr(invitation_email_worker.deliveries, "claim_due", AsyncMock(return_value=[object()]))
    monkeypatch.setattr(invitation_email_worker.deliveries, "oldest_due", _blocked_read)
    monkeypatch.setattr(invitation_email_worker, "deliver", send)
    return invitation_email_worker.run_pass


@pytest.mark.parametrize(
    "worker",
    [_auth_mail, _broadcast_mail, _admission_mail, _invitation_mail],
    ids=["auth", "broadcast", "admission", "invitation"],
)
async def test_a_mail_worker_delivers_its_batch_while_the_age_query_still_runs(
    monkeypatch: pytest.MonkeyPatch, worker: MailWorker
) -> None:
    delivered = anyio.Event()

    async def send(_claim: object) -> None:
        delivered.set()

    run = worker(monkeypatch, send)
    _with_token(monkeypatch)

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(run)
        with anyio.fail_after(5):
            await delivered.wait()
        tasks.cancel_scope.cancel()


async def test_the_invitation_worker_reads_its_backlog_when_no_send_slot_is_free(
    monkeypatch: pytest.MonkeyPatch, due: SignalingDue
) -> None:
    waiting_since = datetime.now(UTC) - timedelta(seconds=60)
    claim_due = AsyncMock()
    monkeypatch.setattr(invitation_email_worker, "BATCH_SIZE", 0)
    monkeypatch.setattr(invitation_email_worker.deliveries, "claim_due", claim_due)
    monkeypatch.setattr(invitation_email_worker.deliveries, "oldest_due", AsyncMock(return_value=waiting_since))
    _with_token(monkeypatch)

    await invitation_email_worker.run_pass()

    assert due == {"invitation_email": waiting_since}
    claim_due.assert_not_awaited()


def _report(provider: str) -> GatewayReportDeliveryRecord:
    return GatewayReportDeliveryRecord(uuid4(), uuid4(), "im", uuid4(), provider_key=provider)


def test_providers_at_counts_the_providers_holding_the_ceiling() -> None:
    slots = DeliverySlots(4)

    slots.start([_report("slack"), _report("slack"), _report("telegram")])

    assert [slots.providers_at(ceiling) for ceiling in (1, 2, 3)] == [2, 1, 0]


def _relay(
    monkeypatch: pytest.MonkeyPatch, *batches: list[GatewayReportDeliveryRecord]
) -> tuple[list[datetime], anyio.Event]:
    """A relay with one slot per provider: it claims ``batches`` in turn, then nothing, and never finishes a delivery."""
    pending = list(batches)
    reads: list[datetime] = []
    read_twice = anyio.Event()

    async def claim_batch(**_kwargs: object) -> list[GatewayReportDeliveryRecord]:
        return pending.pop(0) if pending else []

    async def oldest_due(*, now: datetime) -> datetime | None:
        reads.append(now)
        if len(reads) == 2:
            read_twice.set()
        return now

    async def hold(*_args: object) -> None:
        _ = await anyio.Event().wait()

    async def no_subscriber() -> None:
        _ = await anyio.Event().wait()

    settings = get_settings().model_copy(update={"GATEWAY_REPORT_PROVIDER_CLAIM_LIMIT": 1})
    store = SimpleNamespace(claim_batch=claim_batch, oldest_due=oldest_due)
    monkeypatch.setattr(relay, "get_settings", lambda: settings)
    monkeypatch.setattr(relay, "gateway_report_delivery_dao", store)
    monkeypatch.setattr(relay, "deliver_claim", hold)
    monkeypatch.setattr(relay, "subscribe_wakes", no_subscriber)
    _with_token(monkeypatch)
    return reads, read_twice


async def test_the_relay_still_reads_after_an_empty_claim_while_a_provider_is_full(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads, read_twice = _relay(monkeypatch, [_report("slack")])

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(relay.start_gateway_report_relay)
        with anyio.fail_after(5):
            await read_twice.wait()
        tasks.cancel_scope.cancel()

    assert len(reads) == 2


async def test_the_relay_records_no_backlog_after_an_empty_claim_with_free_providers(
    monkeypatch: pytest.MonkeyPatch, due: SignalingDue
) -> None:
    reads, _read_twice = _relay(monkeypatch)

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(relay.start_gateway_report_relay)
        with anyio.fail_after(5):
            await due.recorded("gateway_report").wait()
        tasks.cancel_scope.cancel()

    assert samples(AGE) == {labels(queue="gateway_report"): 0.0}
    assert reads == []


@pytest.fixture
def acl(monkeypatch: pytest.MonkeyPatch) -> Iterator[AclRedis]:
    redis_cache.reset_circuit()
    access_cache.clear_request_memo()
    client = AclRedis()

    async def get_cache_redis() -> AclRedis:
        return client

    monkeypatch.setattr(access_cache, "get_cache_redis", get_cache_redis)
    monkeypatch.setattr(access_cache, "_ttl_seconds", lambda: 45)
    yield client
    redis_cache.reset_circuit()


def _reads(cache: str, outcome: str) -> dict[Labels, float]:
    return {labels(cache=cache, outcome=outcome): 1}


async def test_each_access_lookup_counts_a_hit_or_a_miss(acl: AclRedis) -> None:
    user = UserRecord(id=uuid4(), tenant_id=uuid4(), display_name="Alice")
    agent_id = uuid4()

    async def counted() -> dict[Labels, float]:
        work_metrics.cache_reads.clear()
        _ = await access_cache.get_cached_level(user, agent_id)
        return samples(READS)

    assert await counted() == _reads("access", "miss")
    snapshot = await access_cache.read_acl_snapshot(user.id, agent_id)
    await access_cache.set_cached_level(user, agent_id, PermissionAccessLevel.USE, observed_ver=snapshot.version)
    assert await counted() == _reads("access", "hit")
    await access_cache.bump_agent_acl_version(agent_id)
    assert await counted() == _reads("access", "miss")
    acl.store[f"acl:v1:{agent_id}:{user.id}"] = "not json"
    assert await counted() == _reads("access", "miss")


@pytest.mark.parametrize("why", ["switched-off", "write-pending", "redis-down"])
async def test_an_access_lookup_that_asks_no_cache_is_a_bypass(
    monkeypatch: pytest.MonkeyPatch, acl: AclRedis, why: str
) -> None:
    user = UserRecord(id=uuid4(), tenant_id=uuid4(), display_name="Alice")
    if why == "switched-off":
        monkeypatch.setattr(access_cache, "_ttl_seconds", lambda: 0)
    elif why == "write-pending":
        monkeypatch.setattr(access_cache, "has_pending_acl_writes", lambda: True)
    else:
        acl.fail = True

    assert await access_cache.get_cached_level(user, uuid4()) is None

    assert samples(READS) == _reads("access", "bypass")


@pytest.fixture
def snapshots(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeRedis]:
    redis_cache.reset_circuit()
    clear_row_memo()
    session_cache._identity_hints.clear()
    client = FakeRedis()

    async def get_client() -> FakeRedis:
        return client

    monkeypatch.setattr(redis_cache, "_client", get_client)
    monkeypatch.setattr(session_cache, "_ttl", lambda: 20)
    monkeypatch.setattr(tenant_cache, "_ttl", lambda: 60)
    yield client
    session_cache._identity_hints.clear()
    redis_cache.reset_circuit()
    clear_row_memo()


async def _session_outcome(user: UserRecord) -> dict[Labels, float]:
    clear_row_memo()
    work_metrics.cache_reads.clear()
    _ = await session_cache.lookup_cached_user(user.id)
    return samples(READS)


async def _warm_session() -> UserRecord:
    user = _user()
    await session_cache.set_cached_user(user, observed=await _observation(user))
    return user


async def test_each_session_lookup_counts_a_hit_or_a_miss(snapshots: FakeRedis) -> None:
    assert await _session_outcome(_user()) == _reads("session", "miss")
    user = await _warm_session()
    assert await _session_outcome(user) == _reads("session", "hit")
    session_cache._identity_hints[user.id] = uuid4()
    assert await _session_outcome(user) == _reads("session", "miss")
    snapshots.store[session_cache.user_version_key(user.id)] = "newer"
    assert await _session_outcome(user) == _reads("session", "miss")
    snapshots.store[session_cache._sess_key(user.id)] = "not json"
    assert await _session_outcome(user) == _reads("session", "miss")


async def test_a_request_memo_hit_asks_no_cache_and_is_not_counted(snapshots: FakeRedis) -> None:
    user = await _warm_session()
    assert await _session_outcome(user) == _reads("session", "hit")

    assert (await session_cache.lookup_cached_user(user.id)).user is not None

    assert samples(READS) == _reads("session", "hit")


@pytest.mark.parametrize("why", ["switched-off", "write-pending", "bound-connection", "redis-down", "second-read-down"])
async def test_a_session_lookup_without_a_redis_answer_is_a_bypass(
    monkeypatch: pytest.MonkeyPatch, snapshots: FakeRedis, why: str
) -> None:
    user = await _warm_session()
    if why == "switched-off":
        monkeypatch.setattr(session_cache, "_ttl", lambda: 0)
    elif why == "write-pending":
        monkeypatch.setattr(session_cache, "has_pending_snapshot_writes", lambda: True)
    elif why == "bound-connection":
        monkeypatch.setattr(session_cache, "get_connection", lambda: object())
    elif why == "redis-down":
        snapshots.fail = True
    else:
        # Without a hint the identity generation is read in a second round trip, and that one fails.
        assert user.identity_id is not None
        session_cache._identity_hints.clear()
        snapshots.fail_gets.add(session_cache.identity_version_key(user.identity_id))

    assert await _session_outcome(user) == _reads("session", "bypass")


def _tenant() -> TenantRecord:
    return TenantRecord(id=uuid4(), name="Acme", slug="acme", tier=OrganizationPlanId.PRO)


async def _tenant_outcome(tenant: TenantRecord) -> dict[Labels, float]:
    work_metrics.cache_reads.clear()
    _ = await tenant_cache.get_cached_tenant(tenant.id)
    return samples(READS)


async def test_each_tenant_lookup_counts_a_hit_or_a_miss(snapshots: FakeRedis) -> None:
    tenant = _tenant()
    assert await _tenant_outcome(tenant) == _reads("tenant", "miss")
    await tenant_cache.set_cached_tenant(tenant, observed_ver=await tenant_cache.peek_tenant_version(tenant.id))
    assert await _tenant_outcome(tenant) == _reads("tenant", "hit")
    snapshots.store[tenant_cache._ver_key(tenant.id)] = "newer"
    assert await _tenant_outcome(tenant) == _reads("tenant", "miss")
    snapshots.store[tenant_cache._row_key(tenant.id)] = '{"ver":"newer"}'
    assert await _tenant_outcome(tenant) == _reads("tenant", "miss")


@pytest.mark.parametrize("why", ["switched-off", "write-pending", "redis-down"])
async def test_a_tenant_lookup_without_a_redis_answer_is_a_bypass(
    monkeypatch: pytest.MonkeyPatch, snapshots: FakeRedis, why: str
) -> None:
    if why == "switched-off":
        monkeypatch.setattr(tenant_cache, "_ttl", lambda: 0)
    elif why == "write-pending":
        monkeypatch.setattr(tenant_cache, "has_pending_snapshot_writes", lambda: True)
    else:
        snapshots.fail = True

    assert await _tenant_outcome(_tenant()) == _reads("tenant", "bypass")
