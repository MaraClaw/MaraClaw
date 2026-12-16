"""Offline safety and measurement contracts for the application pool sweep."""

import json

import anyio
import httpx
import pytest
from fastapi import FastAPI, Response
from scripts.benchmark_db_pool import measure, parse_plan

from app.core import metrics

_TEST_URL = "postgresql://bench:private@127.0.0.1:54321/bench_test"


def test_cli_requires_an_explicit_test_target_before_connecting(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("BENCHMARK_DB_DSN", raising=False)
    monkeypatch.setenv("DATABASE_URL", "postgresql://do-not-print@not-a-database.invalid/live")

    with pytest.raises(SystemExit) as exit_info:
        parse_plan([])

    assert exit_info.value.code == 2
    output = capsys.readouterr()
    assert "BENCHMARK_DB_DSN" in output.err
    assert "do-not-print" not in output.err + output.out


@pytest.mark.parametrize(
    "dsn",
    [
        _TEST_URL.replace("127.0.0.1", "db.example"),
        _TEST_URL.replace("bench_test", "production"),
        _TEST_URL.replace("54321", "65536"),
        _TEST_URL.replace("127.0.0.1", "db.example,127.0.0.1"),
        _TEST_URL + "?hostaddr=192.0.2.1",
        _TEST_URL + "?service=elsewhere",
        _TEST_URL.replace("bench_test", "prod%00_test"),
        _TEST_URL.replace("bench_test", "a" * 63 + "_test"),
        "host=127.0.0.1 password=private dbname=bench_test",
    ],
)
def test_refuses_ambiguous_or_unsafe_targets_without_echoing_credentials(
    dsn: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("BENCHMARK_DB_DSN", dsn)
    with pytest.raises(SystemExit) as exit_info:
        parse_plan([])

    assert exit_info.value.code == 2
    output = capsys.readouterr()
    assert "private" not in output.err + output.out


def test_accidental_dsn_argument_is_not_repeated_by_argparse(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        parse_plan(["--dsn", _TEST_URL])

    assert exit_info.value.code == 2
    output = capsys.readouterr()
    assert "private" not in output.err + output.out


@pytest.mark.parametrize(
    "flags",
    [
        ["--sizes", ""],
        ["--sizes", "1,0"],
        ["--sizes", "2,-1"],
        ["--sizes", "2,2"],
        ["--sizes", "2,,3"],
        ["--sizes", "999", "--connection-budget", "1000"],
        ["--sizes", "1,8,3", "--connection-budget", "8"],
        ["--concurrency", "0"],
        ["--concurrency", "257"],
        ["--requests", "0"],
        ["--requests", "100001"],
        ["--warmup", "-1"],
    ],
)
def test_rejects_invalid_work_or_a_later_size_that_leaves_no_room_for_the_sampler(
    flags: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BENCHMARK_DB_DSN", _TEST_URL)
    with pytest.raises(SystemExit) as exit_info:
        parse_plan(flags)
    assert exit_info.value.code == 2


async def test_warmup_and_other_pool_excluded_and_only_successes_count_towards_throughput(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BENCHMARK_DB_DSN", _TEST_URL)
    plan = parse_plan(["--warmup", "2", "--requests", "4", "--concurrency", "2"])
    checkout = metrics.Histogram("maraclaw_db_pool_checkout_seconds", "", ("pool",), (0.001, 0.1))
    hold = metrics.Histogram("maraclaw_db_pool_hold_seconds", "", ("pool",), (0.005, 0.2))
    monkeypatch.setattr(metrics, "DB_POOL_CHECKOUT_SECONDS", checkout)
    monkeypatch.setattr(metrics, "DB_POOL_HOLD_SECONDS", hold)
    statuses = iter([200, 200, 503, 200, 500, 200])
    app = FastAPI()
    calls = active = peak = 0

    @app.get("/api/health")
    async def health() -> Response:
        nonlocal calls, active, peak
        calls += 1
        active += 1
        peak = max(peak, active)
        checkout.observe(0.1 if calls <= 2 else 0.001, "main")
        hold.observe(0.2 if calls <= 2 else 0.005, "main")
        hold.observe(1.0, "durable")
        await anyio.lowlevel.checkpoint()
        active -= 1
        return Response(status_code=next(statuses))

    async def sample() -> int:
        return 3

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        report = await measure(client, plan, sample)

    assert (calls, peak) == (6, 2)
    assert report["http_503_rate"] == 0.25
    assert report["error_rate"] == 0.5
    rate, elapsed = report["success_rps"], report["elapsed_s"]
    assert isinstance(rate, float)
    assert isinstance(elapsed, float)
    assert rate * elapsed == pytest.approx(2)
    assert (report["checkout_count"], report["hold_count"]) == (4, 4)
    assert (report["checkout_p95_ms"], report["hold_p99_ms"]) == (1, 5)
    assert report["max_lock_waiters"] == 3
    assert report["ok"] is False
    assert "private" not in json.dumps(report, allow_nan=False)


async def test_unavailable_pool_never_reports_throughput_or_invented_latencies(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BENCHMARK_DB_DSN", _TEST_URL)
    plan = parse_plan(["--warmup", "0", "--requests", "2"])
    app = FastAPI()

    @app.get("/api/health", status_code=503)
    async def unavailable() -> None:
        return

    async def sample() -> int:
        return 0

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        report = await measure(client, plan, sample)

    assert report["ok"] is False
    assert report["http_503_rate"] == report["error_rate"] == 1
    assert report["success_rps"] == 0
    assert report["checkout_p95_ms"] is report["hold_p99_ms"] is None
