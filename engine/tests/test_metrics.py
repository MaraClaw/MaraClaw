"""Prometheus metrics: text exposition, request and pool series, and the token-guarded scrape route."""

import asyncio
import hmac
import json
import math
import os
import re
import subprocess
import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from psycopg_pool import PoolTimeout
from pydantic import ValidationError

from app.api import metrics as metrics_api
from app.api.metrics import build_metrics_router
from app.config import Settings, get_settings
from app.core import metrics
from app.db import measured_pool, pool as pool_module
from app.records.agent import AgentRecord
from app.runtime.readiness import Readiness
from app.runtime.tasks import OwnedTasks, RestartPolicy
from app.services import docker_capacity, openclaw_native_capacity as native
from thread_lane_fixtures import ParkedThread
from worker_progress_fixtures import Incarnations, Pacing

TOKEN = "s3cret-token"


class StatsPool:
    def __init__(self, stats: dict[str, int]) -> None:
        self._stats: dict[str, int] = stats

    def get_stats(self) -> dict[str, int]:
        return dict(self._stats)


@pytest.fixture(autouse=True)
def _no_pools(monkeypatch: pytest.MonkeyPatch) -> None:
    pool_module.reset_pool_for_tests()
    for histogram in (metrics.DB_POOL_CHECKOUT_SECONDS, metrics.DB_POOL_HOLD_SECONDS):
        monkeypatch.setattr(histogram, "_series", {})


def test_histogram_renders_cumulative_buckets_sum_and_count_per_label_set() -> None:
    # Given observations on two label sets, one exactly on a bucket bound.
    histogram = metrics.Histogram("demo_seconds", "Demo.", ("route",), (0.125, 1.0))
    for value in (0.0625, 0.5, 4.0):
        histogram.observe(value, "/a")
    histogram.observe(0.125, "/b")

    # When rendered.
    text = metrics.render([histogram.collect()])

    # Then buckets are cumulative with a +Inf overflow, the bound is inclusive, and each label set has sum and count.
    assert text == (
        "# HELP demo_seconds Demo.\n"
        "# TYPE demo_seconds histogram\n"
        'demo_seconds_bucket{route="/a",le="0.125"} 1\n'
        'demo_seconds_bucket{route="/a",le="1"} 2\n'
        'demo_seconds_bucket{route="/a",le="+Inf"} 3\n'
        'demo_seconds_sum{route="/a"} 4.5625\n'
        'demo_seconds_count{route="/a"} 3\n'
        'demo_seconds_bucket{route="/b",le="0.125"} 1\n'
        'demo_seconds_bucket{route="/b",le="1"} 1\n'
        'demo_seconds_bucket{route="/b",le="+Inf"} 1\n'
        'demo_seconds_sum{route="/b"} 0.125\n'
        'demo_seconds_count{route="/b"} 1\n'
    )


def test_a_histogram_without_observations_renders_only_its_header() -> None:
    assert metrics.render([metrics.Histogram("idle_seconds", "Idle.", (), (1.0,)).collect()]) == (
        "# HELP idle_seconds Idle.\n# TYPE idle_seconds histogram\n"
    )


def test_label_values_and_help_text_are_escaped() -> None:
    histogram = metrics.Histogram("esc_seconds", "Back\\slash and\nnewline.", ("route",), (1.0,))
    histogram.observe(0.5, 'a"b\\c\nd')

    lines = metrics.render([histogram.collect()]).splitlines()

    assert lines[0] == "# HELP esc_seconds Back\\\\slash and\\nnewline."
    assert 'esc_seconds_count{route="a\\"b\\\\c\\nd"} 1' in lines


def test_sample_values_use_prometheus_number_syntax() -> None:
    family = metrics.Family(
        "numbers",
        "gauge",
        "Numbers.",
        tuple(
            metrics.Sample("numbers", (("case", name),), value)
            for name, value in (
                ("integer", 3.0),
                ("fraction", 0.25),
                ("small", 2.5e-05),
                ("infinite", math.inf),
                ("not_a_number", math.nan),
            )
        ),
    )

    assert metrics.render([family]).splitlines()[2:] == [
        'numbers{case="integer"} 3',
        'numbers{case="fraction"} 0.25',
        'numbers{case="small"} 2.5e-05',
        'numbers{case="infinite"} +Inf',
        'numbers{case="not_a_number"} NaN',
    ]


def test_repeated_renders_match_the_stored_text() -> None:
    # Given a histogram with two label sets, one that needs escaping, beside a counter and a gauge.
    histogram = metrics.Histogram("work_seconds", "Work.", ("route", "status"), (0.125, 1.0))
    histogram.observe(0.0625, "/a", "200")
    histogram.observe(4.0, "/a", "200")
    histogram.observe(0.5, 'b"\\\n', "500")

    def rendered(done: float, open_now: float) -> str:
        return metrics.render(
            [
                histogram.collect(),
                metrics.counter_family("jobs", "Jobs.", (((("kind", 'q"\\\n'),), done), ((), 1))),
                metrics.gauge_family("open", "Open.", (((("kind", "x"),), open_now),)),
            ]
        )

    # When rendered, then the text is exactly the exposition of these numbers.
    assert rendered(3, 0.5) == (
        "# HELP work_seconds Work.\n"
        "# TYPE work_seconds histogram\n"
        'work_seconds_bucket{route="/a",status="200",le="0.125"} 1\n'
        'work_seconds_bucket{route="/a",status="200",le="1"} 1\n'
        'work_seconds_bucket{route="/a",status="200",le="+Inf"} 2\n'
        'work_seconds_sum{route="/a",status="200"} 4.0625\n'
        'work_seconds_count{route="/a",status="200"} 2\n'
        'work_seconds_bucket{route="b\\"\\\\\\n",status="500",le="0.125"} 0\n'
        'work_seconds_bucket{route="b\\"\\\\\\n",status="500",le="1"} 1\n'
        'work_seconds_bucket{route="b\\"\\\\\\n",status="500",le="+Inf"} 1\n'
        'work_seconds_sum{route="b\\"\\\\\\n",status="500"} 0.5\n'
        'work_seconds_count{route="b\\"\\\\\\n",status="500"} 1\n'
        "# HELP jobs_total Jobs.\n"
        "# TYPE jobs_total counter\n"
        'jobs_total{kind="q\\"\\\\\\n"} 3\n'
        "jobs_total 1\n"
        "# HELP open Open.\n"
        "# TYPE open gauge\n"
        'open{kind="x"} 0.5\n'
    )

    # When the numbers change, then only the numbers change.
    histogram.observe(0.125, "/a", "200")
    histogram.observe(2.0, 'b"\\\n', "500")
    assert rendered(4, 7) == (
        "# HELP work_seconds Work.\n"
        "# TYPE work_seconds histogram\n"
        'work_seconds_bucket{route="/a",status="200",le="0.125"} 2\n'
        'work_seconds_bucket{route="/a",status="200",le="1"} 2\n'
        'work_seconds_bucket{route="/a",status="200",le="+Inf"} 3\n'
        'work_seconds_sum{route="/a",status="200"} 4.1875\n'
        'work_seconds_count{route="/a",status="200"} 3\n'
        'work_seconds_bucket{route="b\\"\\\\\\n",status="500",le="0.125"} 0\n'
        'work_seconds_bucket{route="b\\"\\\\\\n",status="500",le="1"} 1\n'
        'work_seconds_bucket{route="b\\"\\\\\\n",status="500",le="+Inf"} 2\n'
        'work_seconds_sum{route="b\\"\\\\\\n",status="500"} 2.5\n'
        'work_seconds_count{route="b\\"\\\\\\n",status="500"} 2\n'
        "# HELP jobs_total Jobs.\n"
        "# TYPE jobs_total counter\n"
        'jobs_total{kind="q\\"\\\\\\n"} 4\n'
        "jobs_total 1\n"
        "# HELP open Open.\n"
        "# TYPE open gauge\n"
        'open{kind="x"} 7\n'
    )


def test_unknown_request_methods_share_one_label(monkeypatch: pytest.MonkeyPatch) -> None:
    histogram = metrics.Histogram("latency", "Latency.", ("method", "route", "status"), (1.0,))
    monkeypatch.setattr(metrics, "HTTP_REQUEST_SECONDS", histogram)

    for method in ("GET", "BREW", "PROPFIND"):
        metrics.observe_http_request(method, "unmatched-route", 404, 0.5)

    counts = {
        dict(sample.labels)["method"]: sample.value
        for sample in histogram.collect().samples
        if sample.name == "latency_count"
    }
    assert counts == {"GET": 1, "OTHER": 2}


def test_a_scrape_reports_both_pools_and_the_log_drop_total(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given a saturated request pool, an idle durable pool that has counted nothing yet, and seven dropped records.
    main = StatsPool(
        {
            "pool_min": 2,
            "pool_max": 30,
            "pool_size": 30,
            "pool_available": 0,
            "requests_waiting": 12,
            "requests_num": 900,
            "requests_queued": 40,
            "requests_wait_ms": 2500,
            "requests_errors": 3,
            "connections_num": 48,
            "connections_ms": 1275,
            "connections_errors": 5,
            "connections_lost": 2,
            "returns_bad": 7,
        }
    )
    durable = StatsPool({"pool_min": 0, "pool_max": 4, "pool_size": 1, "pool_available": 1, "requests_waiting": 0})
    monkeypatch.setattr(pool_module, "_pool", main)
    monkeypatch.setattr(pool_module, "_durable", (main, durable))
    monkeypatch.setattr(metrics, "get_logging_service", lambda: SimpleNamespace(dropped_total=7))

    # When scraped.
    lines = set(metrics.render_metrics().splitlines())

    # Then each pool reports its size, free connections, queue and counters, and the drop total is a counter.
    assert {
        'maraclaw_db_pool_max_connections{pool="main"} 30',
        'maraclaw_db_pool_connections{pool="main"} 30',
        'maraclaw_db_pool_available_connections{pool="main"} 0',
        'maraclaw_db_pool_waiting_requests{pool="main"} 12',
        'maraclaw_db_pool_requests_total{pool="main"} 900',
        'maraclaw_db_pool_requests_queued_total{pool="main"} 40',
        'maraclaw_db_pool_request_errors_total{pool="main"} 3',
        'maraclaw_db_pool_request_wait_seconds_total{pool="main"} 2.5',
        'maraclaw_db_pool_connection_attempts_total{pool="main"} 48',
        'maraclaw_db_pool_connection_seconds_total{pool="main"} 1.275',
        'maraclaw_db_pool_connection_errors_total{pool="main"} 5',
        'maraclaw_db_pool_connections_lost_total{pool="main"} 2',
        'maraclaw_db_pool_bad_returns_total{pool="main"} 7',
        'maraclaw_db_pool_connection_attempts_total{pool="durable"} 0',
        'maraclaw_db_pool_bad_returns_total{pool="durable"} 0',
        'maraclaw_db_pool_available_connections{pool="durable"} 1',
        'maraclaw_db_pool_waiting_requests{pool="durable"} 0',
        'maraclaw_db_pool_requests_total{pool="durable"} 0',
        "# TYPE maraclaw_db_pool_waiting_requests gauge",
        "# TYPE maraclaw_db_pool_requests_queued_total counter",
        "maraclaw_log_records_dropped_total 7",
        "# TYPE maraclaw_log_records_dropped_total counter",
        "# TYPE maraclaw_http_request_duration_seconds histogram",
        "# TYPE maraclaw_event_loop_lag_seconds histogram",
    } <= lines


def test_a_scrape_before_the_pool_opens_has_no_pool_series() -> None:
    text = metrics.render_metrics()

    assert "# TYPE maraclaw_db_pool_waiting_requests gauge" in text
    assert not [line for line in text.splitlines() if line.startswith("maraclaw_db_pool_") and "{" in line]


async def test_pool_timing_includes_return_after_failure_or_cancellation_but_not_failed_checkout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    main = pool_module.AsyncConnectionPool(name="maraclaw", open=False)
    durable = pool_module.AsyncConnectionPool(name="maraclaw-durable", open=False)
    monkeypatch.setattr(pool_module, "_pool", main)
    monkeypatch.setattr(pool_module, "_durable", (main, durable))
    now = 0.0
    returned = 0
    raw = nullcontext()
    loop = asyncio.get_running_loop()
    observe = metrics.Histogram.observe

    def observe_on_loop(histogram: metrics.Histogram, value: float, *labels: str) -> None:
        assert asyncio.get_running_loop() is loop
        observe(histogram, value, *labels)

    async def checkout(**options: float | None) -> nullcontext[None]:
        nonlocal now
        now += 0.125
        if options["timeout"] == 0:
            raise PoolTimeout
        return raw

    async def release(conn: nullcontext[None]) -> None:
        nonlocal returned, now
        assert conn is raw
        now += 0.25
        returned += 1

    for pool in (main, durable):
        monkeypatch.setattr(pool, "getconn", checkout)
        monkeypatch.setattr(pool, "putconn", release)
    monkeypatch.setattr(measured_pool, "perf_counter", lambda: now)
    monkeypatch.setattr(metrics.Histogram, "observe", observe_on_loop)

    with pytest.raises(PoolTimeout):
        async with main.connection(timeout=0):
            pytest.fail("failed checkout yielded a connection")
    async with main.connection():
        now += 0.5
        live = metrics.render_metrics().splitlines()
    with pytest.raises(ValueError, match="failed work"):
        async with durable.connection():
            raise ValueError("failed work")
    with pytest.raises(TimeoutError):
        async with asyncio.timeout(0), durable.connection():
            await asyncio.Event().wait()

    assert returned == 3
    assert 'maraclaw_db_pool_checkout_seconds_count{pool="main"} 1' in live
    assert not any(line.startswith("maraclaw_db_pool_hold_seconds_count") for line in live)
    lines = (await _scrape(_app(), f"Bearer {TOKEN}")).text.splitlines()
    assert {
        "# TYPE maraclaw_db_pool_checkout_seconds histogram",
        "# TYPE maraclaw_db_pool_hold_seconds histogram",
        'maraclaw_db_pool_checkout_seconds_bucket{pool="main",le="+Inf"} 1',
        'maraclaw_db_pool_checkout_seconds_sum{pool="main"} 0.125',
        'maraclaw_db_pool_hold_seconds_count{pool="main"} 1',
        'maraclaw_db_pool_hold_seconds_sum{pool="main"} 0.75',
        'maraclaw_db_pool_checkout_seconds_count{pool="durable"} 2',
        'maraclaw_db_pool_hold_seconds_bucket{pool="durable",le="+Inf"} 2',
        'maraclaw_db_pool_hold_seconds_sum{pool="durable"} 0.5',
    } <= set(lines)


def _app(token: str = TOKEN) -> FastAPI:
    app = FastAPI()
    app.include_router(build_metrics_router(token))
    return app


async def _scrape(app: FastAPI, authorization: str | bytes | None = None) -> httpx.Response:
    headers: list[tuple[bytes, bytes]] = []
    if authorization is not None:
        headers.append((b"Authorization", authorization.encode() if isinstance(authorization, str) else authorization))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        return await client.get("/api/metrics", headers=headers)


@pytest.mark.parametrize(
    "authorization",
    [
        None,
        "",
        "Bearer",
        "Bearer ",
        "Bearer wrong",
        f"Bearer {TOKEN}-extra",
        f"Bearer  {TOKEN}",
        f"Basic {TOKEN}",
        TOKEN,
        b"Bearer caf\xe9",
    ],
)
async def test_the_metrics_route_refuses_a_request_without_the_exact_bearer_token(
    authorization: str | bytes | None,
) -> None:
    response = await _scrape(_app(), authorization)

    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"
    assert "maraclaw_" not in response.text


@pytest.mark.parametrize("scheme", ["Bearer", "bearer", "BEARER"])
async def test_the_metrics_route_serves_prometheus_text_to_the_right_token(scheme: str) -> None:
    response = await _scrape(_app(), f"{scheme} {TOKEN}")

    assert response.status_code == 200
    assert response.headers["Content-Type"] == "text/plain; version=0.0.4; charset=utf-8"
    assert response.text.endswith("\n")
    assert {
        "# TYPE maraclaw_http_request_duration_seconds histogram",
        "# TYPE maraclaw_cache_redis_calls_total counter",
        "# TYPE maraclaw_cache_redis_breaker_open gauge",
        "# TYPE maraclaw_rate_limit_fail_open_total counter",
        "# TYPE maraclaw_cache_invalidation_settled_total counter",
        "# TYPE maraclaw_cache_invalidation_retried_total counter",
        "# TYPE maraclaw_cache_invalidation_fenced_total counter",
        "# TYPE maraclaw_cache_invalidation_last_batch_size gauge",
        "# TYPE maraclaw_wecom_kf_budget_stopped_total counter",
        "# TYPE maraclaw_model_call_duration_seconds histogram",
        "# TYPE maraclaw_model_first_output_seconds histogram",
        "# TYPE maraclaw_tool_duration_seconds histogram",
        "# TYPE maraclaw_queue_oldest_due_age_seconds gauge",
        "# TYPE maraclaw_snapshot_cache_reads_total counter",
        'maraclaw_docker_lane_running{priority="interactive"} 0',
        'maraclaw_docker_lane_waiting{priority="background"} 0',
        "maraclaw_native_turns_active 0",
        "maraclaw_native_lanes_waiting 0",
        'maraclaw_thread_slots_running{lane="s3-lane"} 0',
        'maraclaw_redis_pool_waiting{pool="pubsub"} 0',
    } <= set(response.text.splitlines())


async def test_a_second_scrape_formats_only_numbers(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given two routes that a first scrape has already rendered.
    latency = metrics.Histogram("latency_seconds", "Latency.", ("method", "route", "status"), (0.125, 1.0))
    monkeypatch.setattr(metrics, "HTTP_REQUEST_SECONDS", latency)
    app = _app()
    for route in ("/a", "/b"):
        metrics.observe_http_request("GET", route, 200, 0.5)
    assert (await _scrape(app, f"Bearer {TOKEN}")).status_code == 200

    quoted: list[str] = []
    numbers: list[float] = []
    escape, number = metrics._escape, metrics._number

    def record_escape(text: str, *, quote: bool) -> str:
        if quote:
            quoted.append(text)
        return escape(text, quote=quote)

    def record_number(value: float) -> str:
        numbers.append(value)
        return number(value)

    monkeypatch.setattr(metrics, "_escape", record_escape)
    monkeypatch.setattr(metrics, "_number", record_number)

    # When the same routes are scraped again with new numbers.
    for route in ("/a", "/b"):
        metrics.observe_http_request("GET", route, 200, 0.0625)
    lines = (await _scrape(app, f"Bearer {TOKEN}")).text.splitlines()

    # Then no label value is escaped and no bucket bound is formatted, only one number per sample line.
    assert quoted == []
    assert len(numbers) == len([line for line in lines if not line.startswith("#")])
    assert 'latency_seconds_count{method="GET",route="/b",status="200"} 2' in lines

    # And a route first seen after a scrape is complete in the next one.
    metrics.observe_http_request("POST", "/c", 201, 0.5)
    lines = (await _scrape(app, f"Bearer {TOKEN}")).text.splitlines()
    assert [line for line in lines if 'route="/c"' in line] == [
        'latency_seconds_bucket{method="POST",route="/c",status="201",le="0.125"} 0',
        'latency_seconds_bucket{method="POST",route="/c",status="201",le="1"} 1',
        'latency_seconds_bucket{method="POST",route="/c",status="201",le="+Inf"} 1',
        'latency_seconds_sum{method="POST",route="/c",status="201"} 0.5',
        'latency_seconds_count{method="POST",route="/c",status="201"} 1',
    ]


async def test_http_scrape_sees_saturation_on_another_thread_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _app()
    scrape_loop = asyncio.get_running_loop()
    ready = asyncio.Future[tuple[asyncio.AbstractEventLoop, asyncio.Event, asyncio.Event]]()
    monkeypatch.setattr(native, "WAITING_LANES_PER_AGENT", 1)
    agent = AgentRecord(id=uuid4(), name="Guest", creator_id=uuid4())

    async def worker() -> None:
        other_loop, advance, drained = asyncio.get_running_loop(), asyncio.Event(), asyncio.Event()
        capacity, held = native.native_capacity(), ParkedThread()
        capacity.reserve(agent.id)
        assert capacity.enqueue(agent, native.LaneKey(agent.id, "waiting"))
        assert not capacity.enqueue(agent, native.LaneKey(agent.id, "refused"))
        docker = docker_capacity.docker_capacity()
        docker.limit = 1
        running = asyncio.create_task(docker.run(held.run, priority=docker_capacity.DockerPriority.BACKGROUND))
        queued = asyncio.Event()

        async def queued_call() -> None:
            queued.set()
            await docker.run(lambda: None)

        pending = asyncio.create_task(queued_call())
        try:
            await asyncio.wait_for(held.entered.wait(), 5)
            await asyncio.wait_for(queued.wait(), 5)
            scrape_loop.call_soon_threadsafe(ready.set_result, (other_loop, advance, drained))
            await asyncio.wait_for(advance.wait(), 5)
        finally:
            held.release.set()
            await asyncio.gather(running, pending)
            capacity.discard_waiting()
            capacity.release(agent.id)
            docker_capacity.shutdown_docker_capacity()
            native.shutdown_native_capacity()
            scrape_loop.call_soon_threadsafe(drained.set)

    worker_task = asyncio.create_task(asyncio.to_thread(lambda: asyncio.run(worker())))
    other_loop, advance, drained = await asyncio.wait_for(ready, 5)
    try:
        active = (await _scrape(app, f"Bearer {TOKEN}")).text.splitlines()
        assert {
            'maraclaw_docker_lane_running{priority="background"} 1',
            'maraclaw_docker_lane_waiting{priority="interactive"} 1',
            "maraclaw_native_turns_active 1",
            "maraclaw_native_lanes_waiting 1",
        } <= set(active)
        refused = next(line for line in active if line.startswith("maraclaw_native_lanes_refused_total "))
        assert int(refused.rsplit(" ", 1)[1]) >= 1
    finally:
        other_loop.call_soon_threadsafe(advance.set)
        await asyncio.wait_for(drained.wait(), 5)
        await worker_task
    idle = (await _scrape(app, f"Bearer {TOKEN}")).text.splitlines()
    assert {
        'maraclaw_docker_lane_running{priority="background"} 0',
        'maraclaw_docker_lane_waiting{priority="interactive"} 0',
        "maraclaw_native_turns_active 0",
        "maraclaw_native_lanes_waiting 0",
        refused,
    } <= set(idle)


async def test_a_scrape_reports_each_required_loop_by_name_only(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given a worker whose plain loop runs, whose second plain loop has died, and whose supervised loop was restarted
    # once and has not beaten since.
    pacing = Pacing()
    tasks = OwnedTasks(pacing.clock, pacing.wait)
    running, died, crashing = Incarnations(None), Incarnations("return"), Incarnations(RuntimeError("crash"), None)
    tasks.start("busy", running(), requirement="loop", progress_budget_seconds=300)
    tasks.start("dead", died(), requirement="loop", progress_budget_seconds=300)
    tasks.start_supervised("mail", crashing, progress_budget_seconds=300, policy=RestartPolicy(5, 30.0))
    _ = await pacing.next_wait()
    pacing.release()
    await crashing.running()
    await running.running()
    pacing.now = 40.0
    app = _app()
    app.state.readiness = Readiness(tasks)

    def no_health_probe(self: Readiness) -> None:
        pytest.fail("the scrape must not log or mutate readiness transitions")

    monkeypatch.setattr(Readiness, "observe_loops", no_health_probe)

    # When scraped.
    response = await _scrape(app, f"Bearer {TOKEN}")

    # Then every loop has its own series, labelled by the loop name alone.
    lines = set(response.text.splitlines())
    assert {
        'maraclaw_worker_loop_ready{loop="busy"} 1',
        'maraclaw_worker_loop_ready{loop="dead"} 0',
        'maraclaw_worker_loop_ready{loop="mail"} 0',
        'maraclaw_worker_loop_stale{loop="busy"} 0',
        'maraclaw_worker_loop_exhausted{loop="busy"} 0',
        'maraclaw_worker_loop_exhausted{loop="dead"} 1',
        'maraclaw_worker_loop_restarts_total{loop="busy"} 0',
        'maraclaw_worker_loop_restarts_total{loop="mail"} 1',
        'maraclaw_worker_loop_seconds_since_beat{loop="busy"} 40',
        "# TYPE maraclaw_worker_loop_ready gauge",
        "# TYPE maraclaw_worker_loop_restarts_total counter",
    } <= lines
    assert all(
        re.fullmatch(r'maraclaw_worker_loop_\w+\{loop="[a-z]+"\} \S+', line)
        for line in lines
        if line.startswith("maraclaw_worker_loop_")
    )
    await tasks.stop()


async def test_the_token_is_compared_in_constant_time(monkeypatch: pytest.MonkeyPatch) -> None:
    compared: list[tuple[bytes, bytes]] = []
    real = hmac.compare_digest

    def spy(presented: bytes, expected: bytes) -> bool:
        compared.append((presented, expected))
        return real(presented, expected)

    monkeypatch.setattr(metrics_api.hmac, "compare_digest", spy)

    await _scrape(_app(), f"Bearer {TOKEN}")
    await _scrape(_app(), "Bearer wrong")

    assert compared == [(TOKEN.encode(), TOKEN.encode()), (b"wrong", TOKEN.encode())]


def test_an_empty_token_never_builds_a_route() -> None:
    with pytest.raises(ValueError, match="non-empty token"):
        build_metrics_router("")


def test_the_route_stays_out_of_the_openapi_schema() -> None:
    assert "/api/metrics" not in _app().openapi()["paths"]


async def test_the_real_app_answers_404_while_no_token_is_configured() -> None:
    from app.main import app

    assert get_settings().METRICS_TOKEN == ""
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/metrics", headers={"Authorization": f"Bearer {TOKEN}"})

    assert response.status_code == 404


def test_the_real_app_mounts_the_route_only_when_a_token_is_configured() -> None:
    probe = (
        "import json\n"
        "from fastapi.routing import iter_route_contexts\n"
        "from app.main import app\n"
        "print(json.dumps('/api/metrics' in {context.path_format for context in iter_route_contexts(app.routes)}))\n"
    )
    engine = Path(__file__).resolve().parents[1]

    def mounted(token: str) -> object:
        completed = subprocess.run(  # noqa: S603 - fixed argv, the interpreter running this test
            [sys.executable, "-c", probe],
            cwd=engine,
            env={**os.environ, "METRICS_TOKEN": token},
            capture_output=True,
            text=True,
            timeout=120,
            check=True,
        )
        return json.loads(completed.stdout.splitlines()[-1])

    assert (mounted(""), mounted(TOKEN)) == (False, True)


def test_metrics_settings_defaults_and_boundaries() -> None:
    defaults = Settings()
    assert defaults.METRICS_TOKEN == ""
    assert defaults.EVENT_LOOP_LAG_INTERVAL_SECONDS == 1.0
    for accepted in (0.1, 60):
        interval = Settings.model_validate(
            {"EVENT_LOOP_LAG_INTERVAL_SECONDS": accepted}
        ).EVENT_LOOP_LAG_INTERVAL_SECONDS
        assert interval == accepted
    for rejected in (0, 0.09, 60.5):
        with pytest.raises(ValidationError):
            Settings.model_validate({"EVENT_LOOP_LAG_INTERVAL_SECONDS": rejected})
