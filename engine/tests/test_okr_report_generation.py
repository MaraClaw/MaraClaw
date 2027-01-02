import json
import sys
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import anyio
import pytest
from tests.llm_retry_fakes import health_model, install_provider_health, trip
from tests.test_transaction_boundaries import pool
from tests.transaction_pool_fakes import CountingPool

from app.core.domain.okr import MemberType
from app.core.json_types import JsonObject, is_json_object, is_json_value
from app.dao.okr_collection_delivery_dao import DeliveryFence, DeliveryFenceError
from app.dao.okr_dao import company_report_dao, member_daily_report_dao
from app.db.session import get_connection
from app.records.agent import AgentRecord
from app.records.llm import LLMModelRecord
from app.records.okr import CompanyReportRecord, MemberDailyReportRecord
from app.records.okr_collection_delivery import DeliveryTally
from app.records.trigger import AgentTriggerRecord
from app.services import okr_report_generation as generation, okr_reporting as reporting
from app.services.llm.provider_health import Admission, is_unavailable, model_key
from app.services.llm.retry_policy import LLMHTTPError
from app.services.okr_collection_run import CollectionRun
from app.services.okr_report_failure import ReportTooLongError
from app.services.trigger_runtime import okr
from app.services.trigger_runtime.executions import ExecutionLeaseLostError
from im_token_cache_fakes import captured_app_log

__all__ = ["pool"]

TENANT = uuid4()
MEMBER = uuid4()
DAY = date(2026, 11, 2)
CLOCK = datetime(2026, 11, 8, tzinfo=UTC)


class ReportStore:
    def __init__(self) -> None:
        self.reports: dict[tuple[str, date, date], CompanyReportRecord] = {}
        self.members: list[MemberDailyReportRecord] = []
        self.clock = CLOCK
        self.phases: list[bool] = []

    async def lock(self, _tenant: UUID) -> None:
        assert get_connection() is not None
        self.phases.append(True)

    async def get(
        self, _tenant: UUID, *, report_type: str, period_start: date, period_end: date
    ) -> CompanyReportRecord | None:
        row = self.reports.get((report_type, period_start, period_end))
        return replace(row) if row else None

    async def publish(self, row: CompanyReportRecord, *, expected_updated_at: datetime | None) -> CompanyReportRecord:
        assert get_connection() is not None
        key = (row.report_type, row.period_start, row.period_end)
        current = self.reports.get(key)
        if current is not None and current.updated_at != expected_updated_at:
            return replace(current)
        self.clock += timedelta(microseconds=1)
        saved = replace(row, updated_at=self.clock, generated_at=self.clock)
        self.reports[key] = saved
        return replace(saved)

    async def watermark(self, _tenant: UUID, start: date, end: date) -> list[tuple[UUID, datetime | None, date]]:
        return sorted(
            (row.id, row.updated_at, row.report_date) for row in self.members if start <= row.report_date <= end
        )

    async def daily(self, _tenant: UUID, day: date) -> list[MemberDailyReportRecord]:
        return [replace(row) for row in self.members if row.report_date == day]

    async def sources(
        self, kind: str, _tenant: UUID, *, period_start: date, period_end: date
    ) -> list[CompanyReportRecord]:
        return [
            replace(row)
            for row in self.reports.values()
            if row.report_type == kind and period_start <= row.period_start <= period_end
        ]

    async def member_get(
        self, _tenant: UUID, *, member_type: str, member_id: UUID, report_date: date
    ) -> MemberDailyReportRecord | None:
        return next(
            (
                replace(row)
                for row in self.members
                if row.member_id == member_id and row.member_type == member_type and row.report_date == report_date
            ),
            None,
        )

    async def member_create(self, *, obj_in: dict[str, object]) -> MemberDailyReportRecord:
        row = MemberDailyReportRecord.from_row({"id": uuid4(), **obj_in, "updated_at": self.clock})
        self.members.append(row)
        return replace(row)

    async def member_update(
        self, *, db_obj: MemberDailyReportRecord, obj_in: dict[str, object]
    ) -> MemberDailyReportRecord:
        # Given a database transaction whose clock predates the snapshot
        self.clock -= timedelta(days=1)
        row = MemberDailyReportRecord.from_row(
            {
                "id": db_obj.id,
                "tenant_id": db_obj.tenant_id,
                "member_type": db_obj.member_type,
                "member_id": db_obj.member_id,
                "report_date": db_obj.report_date,
                **obj_in,
                "updated_at": self.clock,
            }
        )
        self.members = [row if item.id == row.id else item for item in self.members]
        return replace(row)

    async def mark(self, _tenant: UUID, day: date) -> None:
        for key, row in list(self.reports.items()):
            if row.period_start <= day <= row.period_end:
                self.clock += timedelta(microseconds=1)
                self.reports[key] = replace(row, needs_refresh=True, updated_at=self.clock)


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch, pool: CountingPool) -> ReportStore:
    from functools import partial

    state = ReportStore()
    monkeypatch.setattr(company_report_dao, "lock_reporting", state.lock)
    monkeypatch.setattr(company_report_dao, "get_for_period", state.get)
    monkeypatch.setattr(company_report_dao, "publish", state.publish)
    monkeypatch.setattr(company_report_dao, "mark_needs_refresh_for_day", state.mark)
    monkeypatch.setattr(company_report_dao, "list_dailies_in_range", partial(state.sources, "daily"))
    monkeypatch.setattr(company_report_dao, "list_weeklies_in_range", partial(state.sources, "weekly"))
    monkeypatch.setattr(member_daily_report_dao, "source_watermark", state.watermark)
    monkeypatch.setattr(member_daily_report_dao, "list_for_date", state.daily)
    monkeypatch.setattr(member_daily_report_dao, "get_for_member_date", state.member_get)
    monkeypatch.setattr(member_daily_report_dao, "create", state.member_create)
    monkeypatch.setattr(member_daily_report_dao, "update", state.member_update)
    monkeypatch.setattr(
        reporting,
        "list_tracked_okr_members",
        AsyncMock(
            return_value=[
                reporting.CompanyMember(MemberType.USER, MEMBER, "Ada", None, "People"),
            ]
        ),
    )
    monkeypatch.setattr(
        reporting, "_resolve_report_models", AsyncMock(return_value=reporting.ResolvedReportModels(None, None, None))
    )
    return state


def report(kind: str, start: date, end: date, *, dirty: bool = False) -> CompanyReportRecord:
    return CompanyReportRecord(
        id=uuid4(),
        tenant_id=TENANT,
        report_type=kind,
        period_start=start,
        period_end=end,
        content="prior content",
        needs_refresh=dirty,
        updated_at=CLOCK,
    )


@pytest.mark.parametrize("kind", ["daily", "weekly", "monthly"])
@pytest.mark.parametrize("existing", [False, True])
async def test_member_committing_during_model_keeps_target_dirty(
    kind: str,
    existing: bool,
    store: ReportStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    start = DAY.replace(day=1) if kind == "monthly" else DAY
    end = date(2026, 11, 30) if kind == "monthly" else DAY + timedelta(days=6) if kind == "weekly" else DAY
    if existing:
        store.reports[(kind, start, end)] = report(kind, start, end)

    async def model(*_args: object, **_kwargs: object) -> str:
        assert get_connection() is None
        await reporting.upsert_member_daily_report(TENANT, MemberType.USER, MEMBER, DAY, "new progress")
        return "snapshot content"

    monkeypatch.setattr(reporting, "_generate_llm_report_content", model)
    saved = await generation.generate_company_report(TENANT, kind, DAY)
    assert saved.needs_refresh is True
    assert len(store.members) == 1
    assert len(store.reports) == 1


@pytest.mark.parametrize("kind", ["weekly", "monthly"])
@pytest.mark.parametrize("mutation", ["flagged", "changed", "removed", "added"])
async def test_rollup_checks_each_source_and_refresh_flag(
    kind: str,
    mutation: str,
    store: ReportStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_kind = "daily" if kind == "weekly" else "weekly"
    source = report(source_kind, DAY, DAY, dirty=mutation == "flagged")
    key = (source_kind, DAY, DAY)
    store.reports[key] = source

    async def model(*_args: object, **_kwargs: object) -> str:
        if mutation == "changed":
            store.reports[key] = replace(source, updated_at=CLOCK - timedelta(days=1))
        elif mutation == "removed":
            del store.reports[key]
        elif mutation == "added":
            next_day = DAY + timedelta(days=1)
            store.reports[(source_kind, next_day, next_day)] = report(source_kind, next_day, next_day)
        return "rollup"

    monkeypatch.setattr(reporting, "_generate_llm_report_content", model)
    saved = await generation.generate_company_report(TENANT, kind, DAY)
    assert saved.needs_refresh is True


@pytest.mark.parametrize("kind", ["daily", "weekly", "monthly"])
async def test_unchanged_sources_publish_fresh(kind: str, store: ReportStore) -> None:
    saved = await generation.generate_company_report(TENANT, kind, DAY)
    assert saved.needs_refresh is False
    assert saved.content.startswith("# Company")
    assert saved.updated_at is not None
    assert store.phases == [True, True]


@pytest.mark.parametrize("existing", [False, True])
async def test_older_generation_cannot_overwrite_newer_publish(
    existing: bool,
    store: ReportStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if existing:
        store.reports[("daily", DAY, DAY)] = report("daily", DAY, DAY)
    entered, release = anyio.Event(), anyio.Event()
    calls = 0
    results: list[CompanyReportRecord] = []

    async def model(*_args: object, **_kwargs: object) -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            entered.set()
            with anyio.fail_after(3):
                await release.wait()
            return "older snapshot"
        return "newer snapshot"

    async def old() -> None:
        results.append(await generation.generate_company_report(TENANT, "daily", DAY))

    latest: CompanyReportRecord | None = None
    monkeypatch.setattr(reporting, "_generate_llm_report_content", model)
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(old)
        with anyio.fail_after(3):
            await entered.wait()
        try:
            await reporting.upsert_member_daily_report(TENANT, MemberType.USER, MEMBER, DAY, "new snapshot input")
            latest = await generation.generate_company_report(TENANT, "daily", DAY)
        finally:
            release.set()
    assert latest is not None
    assert latest.content == "newer snapshot"
    assert results[0] == latest
    assert len(store.reports) == 1


async def test_primary_and_fallback_failure_preserve_prior_content(
    store: ReportStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prior = report("daily", DAY, DAY, dirty=True)
    store.reports[("daily", DAY, DAY)] = prior
    primary = LLMModelRecord(id=uuid4(), label="primary", provider="openai", model="primary", api_key_encrypted="")
    fallback = replace(primary, id=uuid4(), model="fallback")
    monkeypatch.setattr(
        reporting,
        "_resolve_report_models",
        AsyncMock(
            return_value=reporting.ResolvedReportModels(primary=primary, fallback=fallback, okr_agent_id=None),
        ),
    )
    failed = AsyncMock(side_effect=TimeoutError("provider timeout"))
    monkeypatch.setattr(reporting, "chat_complete", failed)
    with pytest.raises(RuntimeError, match="All configured OKR report models failed"):
        await generation.generate_company_report(TENANT, "daily", DAY)
    assert failed.await_count == 2
    assert store.reports[("daily", DAY, DAY)] == prior
    assert get_connection() is None


@pytest.mark.parametrize("kind", ["daily", "weekly", "monthly"])
async def test_member_watermark_detects_earlier_database_timestamp(
    kind: str,
    store: ReportStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await reporting.upsert_member_daily_report(TENANT, MemberType.USER, MEMBER, DAY, "before")
    before = store.members[0].updated_at

    async def model(*_args: object, **_kwargs: object) -> str:
        await reporting.upsert_member_daily_report(TENANT, MemberType.USER, MEMBER, DAY, "after")
        return "before snapshot"

    monkeypatch.setattr(reporting, "_generate_llm_report_content", model)
    saved = await generation.generate_company_report(TENANT, kind, DAY)
    assert saved.needs_refresh is True
    assert store.members[0].updated_at != before
    assert before is not None
    assert store.members[0].updated_at is not None
    assert store.members[0].updated_at < before


async def test_fallback_success_runs_without_connection(store: ReportStore, monkeypatch: pytest.MonkeyPatch) -> None:
    primary = LLMModelRecord(id=uuid4(), provider="openai", model="primary", api_key_encrypted="", label="primary")
    fallback = replace(primary, id=uuid4(), model="fallback")
    monkeypatch.setattr(
        reporting,
        "_resolve_report_models",
        AsyncMock(
            return_value=reporting.ResolvedReportModels(primary, fallback, None),
        ),
    )
    called: list[str] = []

    async def complete(**kwargs: object) -> dict[str, object]:
        assert get_connection() is None
        called.append(str(kwargs["model"]))
        if kwargs["model"] == "primary":
            raise TimeoutError("primary timeout")
        return {"choices": [{"message": {"content": "fallback success"}}]}

    monkeypatch.setattr(reporting, "chat_complete", complete)
    saved = await generation.generate_company_report(TENANT, "daily", DAY)
    assert called == ["primary", "fallback"]
    assert "fallback success" in saved.content
    assert saved.needs_refresh is False


def _answering(monkeypatch: pytest.MonkeyPatch, **outcomes: str | Exception) -> list[str]:
    """Replace the provider call with one that plays each model's outcome and returns the models it was asked."""
    asked: list[str] = []

    async def complete(**kwargs: object) -> dict[str, object]:
        asked.append(str(kwargs["model"]))
        outcome = outcomes[str(kwargs["model"])]
        if isinstance(outcome, Exception):
            raise outcome
        return {"choices": [{"message": {"content": outcome}}]}

    monkeypatch.setattr(reporting, "chat_complete", complete)
    return asked


async def _generate(primary: LLMModelRecord, fallback: LLMModelRecord | None = None) -> str:
    return await reporting._generate_llm_report_content(
        TENANT,
        "daily",
        DAY,
        DAY,
        {},
        fallback_content="deterministic report",
        models=reporting.ResolvedReportModels(primary, fallback, None),
    )


async def test_open_primary_is_skipped_for_the_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given an open primary circuit and a healthy fallback.
    tracker, _clock = install_provider_health(monkeypatch, threshold=2)
    primary, fallback = health_model("primary"), health_model("fallback")
    trip(tracker, primary, failures=2)
    asked = _answering(monkeypatch, primary="unused", fallback="fallback report")

    # When the report is generated.
    content = await _generate(primary, fallback)

    # Then only the fallback was asked, and it wrote the report.
    assert asked == ["fallback"]
    assert "fallback report" in content


async def test_no_healthy_model_publishes_the_deterministic_report_without_a_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Given both models' circuits are open.
    tracker, _clock = install_provider_health(monkeypatch, threshold=2)
    primary, fallback = health_model("primary"), health_model("fallback")
    trip(tracker, primary, failures=2)
    trip(tracker, fallback, failures=2)
    asked = _answering(monkeypatch, primary="unused", fallback="unused")
    warnings: list[str] = []
    monkeypatch.setattr(reporting.logger, "warning", lambda message: warnings.append(message))

    # When the report is generated.
    content = await _generate(primary, fallback)

    # Then it falls back to the deterministic content with no provider request and one warning.
    assert content == "deterministic report"
    assert asked == []
    assert len(warnings) == 1


async def test_retryable_failures_are_recorded_and_then_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given a provider that answers 503 and a circuit that opens after two failures.
    _tracker, _clock = install_provider_health(monkeypatch, threshold=2)
    primary = health_model("primary")
    asked = _answering(monkeypatch, primary=LLMHTTPError(503, "upstream busy"))

    # When the report is generated three times.
    for _ in range(2):
        with pytest.raises(RuntimeError, match="All configured OKR report models failed"):
            await _generate(primary)
    content = await _generate(primary)

    # Then the first two reached the provider and raised; the third was refused before it.
    assert asked == ["primary", "primary"]
    assert content == "deterministic report"
    assert is_unavailable(primary)


async def test_refused_primary_does_not_hide_a_failing_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given an open primary and a fallback that fails.
    tracker, _clock = install_provider_health(monkeypatch, threshold=2)
    primary, fallback = health_model("primary"), health_model("fallback")
    trip(tracker, primary, failures=2)
    asked = _answering(monkeypatch, primary="unused", fallback=LLMHTTPError(503, "upstream busy"))

    # When the report is generated.
    # Then the failure still raises, so the prior report is kept instead of replaced by the deterministic one.
    with pytest.raises(RuntimeError, match="All configured OKR report models failed"):
        await _generate(primary, fallback)
    assert asked == ["fallback"]


async def test_successful_probe_closes_the_circuit(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given an open circuit whose cooldown has ended.
    tracker, clock = install_provider_health(monkeypatch, threshold=2)
    primary = health_model("primary")
    key = model_key(primary)
    assert key is not None
    trip(tracker, primary, failures=2)
    clock.advance(30)
    asked = _answering(monkeypatch, primary="probe report")

    # When the report is generated as the probe and the provider answers.
    content = await _generate(primary)

    # Then the circuit is closed.
    assert "probe report" in content
    assert asked == ["primary"]
    assert tracker.admit(key) is Admission.CALL


@pytest.mark.parametrize("kind", ["weekly", "monthly"])
async def test_rollup_stays_dirty_until_missing_intermediate_is_generated(kind: str, store: ReportStore) -> None:
    await reporting.upsert_member_daily_report(TENANT, MemberType.USER, MEMBER, DAY, "submitted progress")
    first = await generation.generate_company_report(TENANT, kind, DAY)
    second = await generation.generate_company_report(TENANT, kind, DAY)
    assert first.needs_refresh is True
    assert second.needs_refresh is True
    await generation.generate_company_report(TENANT, "daily", DAY)
    if kind == "monthly":
        await generation.generate_company_report(TENANT, "weekly", DAY)
    complete = await generation.generate_company_report(TENANT, kind, DAY)
    assert complete.needs_refresh is False


class SettingsDb:
    def __init__(self, row: dict[str, object] | None) -> None:
        self.row = row

    async def fetchone(self, _sql: str, _params: object) -> dict[str, object] | None:
        return self.row


EXECUTION = uuid4()
TOKEN = "worker:token"


def firing(name: str, period: str | None = "2026-11-25") -> AgentTriggerRecord:
    config: JsonObject = {"_execution_id": str(EXECUTION), "_lease_token": TOKEN}
    if period is not None:
        config["okr_period"] = period
    return AgentTriggerRecord(uuid4(), uuid4(), name=name, type="cron", config=config)


@pytest.fixture
def okr_run(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    tenant_id = uuid4()
    state = SimpleNamespace(
        tenant_id=tenant_id,
        settings={"enabled": True, "daily_report_enabled": True},
        calls=[],
        agent=AgentRecord(uuid4(), "OKR", uuid4(), tenant_id=tenant_id),
    )

    @asynccontextmanager
    async def connection() -> AsyncGenerator[SettingsDb]:
        yield SettingsDb(state.settings)

    def recorder(label: str) -> AsyncMock:
        async def call(*args: object, **kwargs: object) -> DeliveryTally | None:
            state.calls.append((label, args, kwargs))
            return DeliveryTally() if label == "collection" else None

        return AsyncMock(side_effect=call)

    monkeypatch.setattr(okr, "agent_dao", SimpleNamespace(get=AsyncMock(return_value=state.agent)))
    monkeypatch.setattr(okr, "connection_ctx", connection)
    monkeypatch.setattr(okr, "run_collection", recorder("collection"))
    monkeypatch.setattr(reporting, "generate_company_daily_report", recorder("daily"))
    monkeypatch.setattr(reporting, "generate_company_weekly_report", recorder("weekly"))
    monkeypatch.setattr(reporting, "generate_company_monthly_report", recorder("monthly"))
    return state


@pytest.mark.parametrize(
    ("name", "label"),
    [
        ("daily_okr_report", "daily"),
        ("weekly_okr_report", "weekly"),
        ("monthly_okr_report", "monthly"),
        ("daily_okr_collection", "collection"),
    ],
)
async def test_okr_execution_runs_for_the_period_it_is_keyed_by(
    okr_run: SimpleNamespace, name: str, label: str
) -> None:
    # Given an execution carrying its report period, When it runs a day later than it was due
    guard = Mock()
    await okr.run_okr_firing(firing(name), guard=guard)
    # Then the one matching generation or send ran for exactly that period, never for the current date
    [(called, args, kwargs)] = okr_run.calls
    assert called == label
    day = date(2026, 11, 25)
    if label == "collection":
        assert args == (CollectionRun(DeliveryFence(EXECUTION, TOKEN), okr_run.tenant_id, day),)
        assert kwargs == {"guard": guard}
    else:
        assert args == (okr_run.tenant_id, day)
        assert kwargs == {}
    guard.assert_called()


async def test_a_finished_okr_execution_is_logged_by_trigger_and_agent(okr_run: SimpleNamespace) -> None:
    # Given a report trigger
    trigger = firing("weekly_okr_report")
    # When its execution runs
    with captured_app_log() as log:
        await okr.run_okr_firing(trigger, guard=Mock())
    # Then the line names both by id
    assert len(okr_run.calls) == 1
    (line,) = log
    assert trigger.name not in line
    assert line.endswith(f"OKR firing {trigger.id} of agent {trigger.agent_id} done for 2026-11-25\n")


@pytest.mark.parametrize(
    "settings",
    [None, {"enabled": False, "daily_report_enabled": True}],
)
@pytest.mark.parametrize("name", ["daily_okr_report", "daily_okr_collection"])
async def test_okr_execution_without_enabled_okr_completes_without_work(
    okr_run: SimpleNamespace, name: str, settings: dict[str, object] | None
) -> None:
    # Given a tenant without OKR enabled
    okr_run.settings = settings
    # When the execution runs, Then there is nothing to send and nothing raised
    await okr.run_okr_firing(firing(name), guard=Mock())
    assert okr_run.calls == []


async def test_collection_needs_daily_reports_enabled_but_reports_do_not(okr_run: SimpleNamespace) -> None:
    # Given daily collection switched off while OKR stays on
    okr_run.settings = {"enabled": True, "daily_report_enabled": False}
    # When both kinds of execution run
    await okr.run_okr_firing(firing("daily_okr_collection"), guard=Mock())
    await okr.run_okr_firing(firing("daily_okr_report"), guard=Mock())
    # Then only the report was generated
    assert [call[0] for call in okr_run.calls] == ["daily"]


async def test_okr_execution_without_a_period_fails_so_it_is_retried_not_run_for_today(
    okr_run: SimpleNamespace,
) -> None:
    # Given an execution that lost its period, When it runs, Then it raises instead of picking a date itself
    with pytest.raises(ValueError, match="report period"):
        await okr.run_okr_firing(firing("daily_okr_report", period=None), guard=Mock())
    assert okr_run.calls == []


async def test_okr_execution_stops_before_sending_once_the_lease_is_lost(okr_run: SimpleNamespace) -> None:
    # Given a lease guard that has already lost
    def lost() -> None:
        raise ExecutionLeaseLostError("taken over")

    # When the execution runs, Then the lost lease stops it before any send or generation
    with pytest.raises(ExecutionLeaseLostError):
        await okr.run_okr_firing(firing("daily_okr_collection"), guard=lost)
    assert okr_run.calls == []


@pytest.mark.parametrize(
    ("tally", "outcome"),
    [
        (DeliveryTally(sent=3, ineligible=1), None),
        (DeliveryTally(sent=1, pending=2, uncertain=1), okr.CollectionIncompleteError),
        (DeliveryTally(sent=1, failed=1), okr.CollectionUnresolvedError),
        (DeliveryTally(sent=1, uncertain=1), okr.CollectionUnresolvedError),
    ],
)
async def test_collection_settles_by_what_its_recipients_persisted(
    okr_run: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, tally: DeliveryTally, outcome: type[Exception] | None
) -> None:
    # Given a collection whose recipients stand as persisted
    monkeypatch.setattr(okr, "run_collection", AsyncMock(return_value=tally))
    # When it finishes, Then it completes only with nothing left to retry or unresolved, and says why it did not
    if outcome is None:
        await okr.run_okr_firing(firing("daily_okr_collection"), guard=Mock())
        return
    with pytest.raises(outcome, match="2026-11-25"):
        await okr.run_okr_firing(firing("daily_okr_collection"), guard=Mock())


async def test_a_delivery_fence_lost_during_a_collection_is_a_lease_loss(
    okr_run: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a collection whose ledger write finds another worker owns the execution
    monkeypatch.setattr(okr, "run_collection", AsyncMock(side_effect=DeliveryFenceError("replaced")))
    # When it runs, Then the invocation stops as a lease loss, not as a retryable failure
    with pytest.raises(ExecutionLeaseLostError, match="replaced"):
        await okr.run_okr_firing(firing("daily_okr_collection"), guard=Mock())


async def test_a_collection_without_an_execution_lease_fails_so_it_is_retried(okr_run: SimpleNamespace) -> None:
    # Given a collection firing that does not name the execution it runs for
    bare = AgentTriggerRecord(
        uuid4(), uuid4(), name="daily_okr_collection", type="cron", config={"okr_period": "2026-11-25"}
    )
    # When it runs, Then it raises before sending anything instead of sending untracked
    with pytest.raises(ValueError, match="execution lease"):
        await okr.run_okr_firing(bare, guard=Mock())
    assert okr_run.calls == []


async def _submit_dailies(
    monkeypatch: pytest.MonkeyPatch, store: ReportStore, reports: dict[str, str], missing: Sequence[str] = ()
) -> None:
    """Track these members and store the reports of those who submitted."""
    roster = {name: uuid4() for name in [*reports, *missing]}
    members = [reporting.CompanyMember(MemberType.USER, roster[name], name, None, "People") for name in roster]
    monkeypatch.setattr(reporting, "list_tracked_okr_members", AsyncMock(return_value=members))
    for name, content in reports.items():
        await store.member_create(
            obj_in={
                "tenant_id": TENANT,
                "member_type": MemberType.USER,
                "member_id": roster[name],
                "report_date": DAY,
                "content": content,
            }
        )


def _source_of(messages: object) -> str:
    """The source data in the user message of one provider request."""
    assert is_json_value(messages)
    assert isinstance(messages, list)
    user = messages[-1]
    assert is_json_object(user)
    content = user["content"]
    assert isinstance(content, str)
    return content.split("Source data (JSON):\n", 1)[1]


def _limited_models(monkeypatch: pytest.MonkeyPatch, **limits: int | Exception) -> list[tuple[str, str]]:
    """Configure these models, primary first, and return the ``(model, source data)`` pairs they are sent.

    A model answers source data up to its limit and rejects anything longer; one with an exception always raises it.
    """
    primary, fallback = (*(health_model(name) for name in limits), None)[:2]
    monkeypatch.setattr(
        reporting,
        "_resolve_report_models",
        AsyncMock(return_value=reporting.ResolvedReportModels(primary, fallback, None)),
    )
    sent: list[tuple[str, str]] = []

    async def complete(**kwargs: object) -> dict[str, object]:
        name, source = str(kwargs["model"]), _source_of(kwargs["messages"])
        sent.append((name, source))
        limit = limits[name]
        if isinstance(limit, Exception):
            raise limit
        if len(source) > limit:
            raise LLMHTTPError(400, '{"error": {"code": "context_length_exceeded"}}')
        return {"choices": [{"message": {"content": f"written by {name}"}}]}

    monkeypatch.setattr(reporting, "chat_complete", complete)
    return sent


async def _daily_source(
    monkeypatch: pytest.MonkeyPatch, store: ReportStore, reports: dict[str, str], missing: Sequence[str] = ()
) -> str:
    """Generate the daily report for this roster and return the source data that reached the model."""
    await _submit_dailies(monkeypatch, store, reports, missing)
    sent = _limited_models(monkeypatch, primary=sys.maxsize)
    await generation.generate_company_report(TENANT, "daily", DAY)
    [(_, source)] = sent
    return source


def _quotes(lines: list[str]) -> list[list[str]]:
    """The ``[author, text]`` pairs of a group's ``Bucket N: author: text | author: text`` lines."""
    return [quote.split(": ", 1) for line in lines for quote in line.split(": ", 1)[1].split(" | ")]


async def test_daily_reports_that_fit_keep_their_full_excerpt(
    store: ReportStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given 20 members with long reports
    long_reports = {f"Member {number:03d}": "x" * 2000 for number in range(20)}

    # When the daily report is generated
    source = await _daily_source(monkeypatch, store, long_reports)

    # Then each report arrives at the full excerpt length
    payload = json.loads(source)
    assert [len(item["content"]) for item in payload["submitted_reports"]] == [1200] * 20
    # And the data carries no indentation and no second list of the submitters
    assert source == json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    assert "submitted_members" not in payload

    # Given 300 members whose short reports still fit together
    short_reports = {f"Writer {number:03d}": "x" * 100 for number in range(300)}

    # When the daily report is generated again
    payload = json.loads(await _daily_source(monkeypatch, store, short_reports))

    # Then no report is cut
    assert [item["content"] for item in payload["submitted_reports"]] == ["x" * 100] * 300


async def test_daily_reports_are_cut_alike_before_they_are_grouped(
    store: ReportStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given 100 long reports, which do not fit at 1,200 or at 600 characters each
    reports = {f"Member {number:03d}": "x" * 2000 for number in range(100)}

    # When the daily report is generated
    payload = json.loads(await _daily_source(monkeypatch, store, reports))

    # Then every member still has a single report, all cut to the same 300 characters
    assert [item["member_name"] for item in payload["submitted_reports"]] == list(reports)
    assert [len(item["content"]) for item in payload["submitted_reports"]] == [300] * 100
    assert "submitted_groups" not in payload


async def test_a_large_daily_roster_is_grouped_and_names_everyone(
    store: ReportStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given 400 long reports and 100 missing members, where one report opens with a blocker and another
    # mentions one only far past any excerpt
    reports = {f"Member {number:03d}": "x" * 2000 for number in range(400)}
    reports["Member 045"] = "blocked " + "x" * 1992
    reports["Member 065"] = "y" * 1992 + " blocked"
    absent = [f"Absent {number:03d}" for number in range(100)]

    # When the daily report is generated
    source = await _daily_source(monkeypatch, store, reports, missing=absent)

    # Then the grouped data stays within the budget and names everyone exactly once
    assert len(source) <= generation.DAILY_SOURCE_CHAR_BUDGET
    payload = json.loads(source)
    groups = payload["submitted_groups"]
    assert sorted(name for group in groups for name in group["members"]) == list(reports)
    assert payload["missing_members"] == absent
    assert payload["note"] == generation.GROUPED_NOTE
    # And the risks of the blocked member's group quote that report with its author
    [blocked_group] = [group for group in groups if "Member 045" in group["members"]]
    [(author, text)] = _quotes(blocked_group["risks"])
    assert author == "Member 045"
    assert text.startswith("blocked ")
    # And every text quoted as a risk shows the word that makes it one
    risk_texts = [text for group in groups for _, text in _quotes(group["risks"])]
    assert all(any(word in text.lower() for word in reporting.RISK_KEYWORDS) for text in risk_texts)


async def test_a_roster_beyond_the_budget_still_names_everyone(
    store: ReportStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a budget that no form of 40 long reports can meet
    monkeypatch.setattr(generation, "DAILY_SOURCE_CHAR_BUDGET", 1_000)
    reports = {f"Member {number:03d}": "x" * 2000 for number in range(40)}

    # When the daily report is generated
    source = await _daily_source(monkeypatch, store, reports)

    # Then the shortest form is sent although it is too long, and it still names everyone
    assert len(source) > 1_000
    groups = json.loads(source)["submitted_groups"]
    assert [name for group in groups for name in group["members"]] == list(reports)
    assert {len(text) for group in groups for _, text in _quotes(group["updates"])} == {100}


LONG_REPORTS = {f"Member {number:03d}": "x" * 2000 for number in range(40)}


def _report_lengths(source: str) -> set[int]:
    """The lengths of the single reports in the source data."""
    return {len(item["content"]) for item in json.loads(source)["submitted_reports"]}


async def test_a_rejected_daily_request_is_sent_again_with_less_source_data(
    store: ReportStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given 40 long reports that fit the budget and a model that takes only 20,000 characters of them
    await _submit_dailies(monkeypatch, store, LONG_REPORTS)
    sent = _limited_models(monkeypatch, primary=20_000)

    # When the daily report is generated
    saved = await generation.generate_company_report(TENANT, "daily", DAY)

    # Then the reports are cut step by step until the model takes them, and its answer is published
    assert [_report_lengths(source) for _, source in sent] == [{1200}, {600}, {300}]
    assert [item["member_name"] for item in json.loads(sent[-1][1])["submitted_reports"]] == list(LONG_REPORTS)
    assert "written by primary" in saved.content
    assert saved.needs_refresh is False


async def test_the_fallback_gets_the_full_source_data_before_any_report_is_cut(
    store: ReportStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a primary that takes little source data and a fallback that takes all of it
    await _submit_dailies(monkeypatch, store, LONG_REPORTS)
    sent = _limited_models(monkeypatch, primary=20_000, fallback=sys.maxsize)

    # When the daily report is generated
    saved = await generation.generate_company_report(TENANT, "daily", DAY)

    # Then the fallback writes it from the uncut excerpts
    assert [(name, _report_lengths(source)) for name, source in sent] == [("primary", {1200}), ("fallback", {1200})]
    assert "written by fallback" in saved.content


@pytest.mark.parametrize("status", [400, 413, 422])
async def test_only_a_model_that_rejected_the_request_is_asked_again(
    status: int, store: ReportStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a primary that is down and a fallback that rejects whatever it is sent
    await _submit_dailies(monkeypatch, store, LONG_REPORTS)
    prior = report("daily", DAY, DAY, dirty=True)
    store.reports[("daily", DAY, DAY)] = prior
    rejection = LLMHTTPError(status, "input too long")
    sent = _limited_models(monkeypatch, primary=TimeoutError("provider timeout"), fallback=rejection)

    # When the daily report is generated
    with pytest.raises(RuntimeError, match="All configured OKR report models failed"):
        await generation.generate_company_report(TENANT, "daily", DAY)

    # Then the primary was asked once and the fallback once per form, each shorter and still naming everyone
    assert [name for name, _ in sent] == ["primary"] + ["fallback"] * 5
    sizes = [len(source) for _, source in sent[1:]]
    assert sizes == sorted(set(sizes), reverse=True)
    groups = json.loads(sent[-1][1])["submitted_groups"]
    assert [name for group in groups for name in group["members"]] == list(LONG_REPORTS)
    # And the earlier report stays
    assert store.reports[("daily", DAY, DAY)] == prior


@pytest.mark.parametrize("failure", [LLMHTTPError(401, "bad key"), LLMHTTPError(503, "busy"), TimeoutError("slow")])
async def test_other_failures_are_not_answered_with_less_source_data(
    failure: Exception, store: ReportStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a model that fails for a reason no shorter prompt can change
    await _submit_dailies(monkeypatch, store, LONG_REPORTS)
    sent = _limited_models(monkeypatch, primary=failure)

    # When the daily report is generated, Then it fails after one request
    with pytest.raises(RuntimeError, match="All configured OKR report models failed"):
        await generation.generate_company_report(TENANT, "daily", DAY)
    assert len(sent) == 1


async def test_a_rejected_request_is_never_repeated_unchanged(
    store: ReportStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given short reports, which no excerpt length cuts, and a model that takes nothing
    await _submit_dailies(monkeypatch, store, dict.fromkeys(LONG_REPORTS, "x" * 50))
    sent = _limited_models(monkeypatch, primary=0)

    # When the daily report is generated
    with pytest.raises(ReportTooLongError):
        await generation.generate_company_report(TENANT, "daily", DAY)

    # Then only the whole reports and one grouped form were sent
    assert [list(json.loads(source))[-1] for _, source in sent] == ["submitted_reports", "submitted_groups"]


@pytest.mark.parametrize("kind", ["daily", "weekly"])
async def test_a_report_too_long_for_every_model_fails_for_good(
    kind: str, store: ReportStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given two models that take less than the shortest source data, and an earlier report
    await _submit_dailies(monkeypatch, store, LONG_REPORTS)
    end = DAY + timedelta(days=6) if kind == "weekly" else DAY
    prior = report(kind, DAY, end, dirty=True)
    store.reports[(kind, DAY, end)] = prior
    sent = _limited_models(monkeypatch, primary=100, fallback=50)

    # When the report is generated, Then the error says that no attempt can succeed
    with pytest.raises(ReportTooLongError):
        await generation.generate_company_report(TENANT, kind, DAY)

    # And both models had the shortest source data, and the earlier report stays
    [(first, shortest), (second, same)] = sent[-2:]
    assert (first, second) == ("primary", "fallback")
    assert shortest == same
    assert store.reports[(kind, DAY, end)] == prior


@pytest.mark.parametrize(
    "rejection",
    [
        LLMHTTPError(400, "prompt is too long: 213462 tokens > 200000 maximum"),
        LLMHTTPError(400, "input length and `max_tokens` exceed context limit: 188240 + 21333 > 200000"),
        LLMHTTPError(400, "Your input exceeds the context window of this model"),
        LLMHTTPError(400, "This model's maximum context length is 8192 tokens. However, you requested 9000 tokens"),
        LLMHTTPError(400, "The input token count (1196265) exceeds the maximum number of tokens allowed (1048575)"),
        LLMHTTPError(400, "This model's maximum prompt length is 131072 but the request contains 537812 tokens"),
        LLMHTTPError(400, "Range of input length should be [1, 30720]"),
        LLMHTTPError(400, '{"code":"1261","message":"Prompt exceeds max length"}'),
        LLMHTTPError(400, "Prompt tokens too long"),
        LLMHTTPError(400, "Invalid request: Your request exceeded model token limit: 8192"),
        LLMHTTPError(400, "The decoder prompt (length 9000) is longer than the maximum model length of 8192"),
        LLMHTTPError(400, "the request exceeds the available context size, try increasing it"),
        LLMHTTPError(413, ""),
    ],
    ids=str,
)
async def test_each_provider_wording_of_a_prompt_too_long_fails_for_good(
    rejection: LLMHTTPError, monkeypatch: pytest.MonkeyPatch, store: ReportStore
) -> None:
    # Given a model whose provider rejects every length in its own words
    _limited_models(monkeypatch, primary=rejection)

    # When the daily report is generated, Then the error says that no attempt can succeed
    with pytest.raises(ReportTooLongError):
        await generation.generate_company_report(TENANT, "daily", DAY)


@pytest.mark.parametrize(
    "rejection",
    [
        LLMHTTPError(400, "Your credit balance is too low to access the Anthropic API"),
        LLMHTTPError(400, "API key not valid. Please pass a valid API key."),
        LLMHTTPError(422, "temperature: Input should be less than or equal to 1"),
    ],
    ids=str,
)
async def test_a_rejection_that_an_admin_can_lift_keeps_the_retries(
    rejection: LLMHTTPError, monkeypatch: pytest.MonkeyPatch, store: ReportStore
) -> None:
    # Given a model that rejects every request for a reason other than its length
    _limited_models(monkeypatch, primary=rejection)

    # When the daily report is generated, Then it fails as an attempt that may be repeated
    with pytest.raises(RuntimeError, match="All configured OKR report models failed"):
        await generation.generate_company_report(TENANT, "daily", DAY)
