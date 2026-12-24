"""Counter and gauge primitives of ``core/metrics.py``: naming, the shared text format and caller-owned values."""

import asyncio
from unittest.mock import AsyncMock

import pytest
import redis.asyncio as redis

from app.core import events, metrics, rate_limit, redis_cache, thread_slots, work_metrics
from app.db import session
from app.services import cache_invalidation_worker as worker, docker_capacity, openclaw_native_capacity


def test_a_counter_name_ends_in_total_exactly_once() -> None:
    assert metrics.counter_family("maraclaw_jobs", "Jobs.", ()).name == "maraclaw_jobs_total"
    assert metrics.counter_family("maraclaw_jobs_total", "Jobs.", ()).name == "maraclaw_jobs_total"


def test_additional_families_render_after_the_built_in_ones_in_the_existing_format() -> None:
    calls = metrics.counter_family("maraclaw_probe_calls", "Probe calls.", [((("outcome", "ok"),), 2.0), (((), 1.0))])
    open_now = metrics.gauge_family("maraclaw_probe_open", "Probe open.", [((), 1.0)])

    text = metrics.render_metrics([calls, open_now])

    assert (
        "# HELP maraclaw_probe_calls_total Probe calls.\n# TYPE maraclaw_probe_calls_total counter\n"
        'maraclaw_probe_calls_total{outcome="ok"} 2\nmaraclaw_probe_calls_total 1\n'
    ) in text
    assert "# TYPE maraclaw_probe_open gauge\nmaraclaw_probe_open 1\n" in text
    assert text.index("maraclaw_event_loop_lag_seconds") < text.index("maraclaw_probe_calls_total")


def test_a_scrape_without_additional_families_is_the_scrape_it_always_was() -> None:
    assert metrics.render_metrics() == metrics.render_metrics(())
    assert "maraclaw_probe" not in metrics.render_metrics()


def test_the_domain_families_render_from_plain_state_with_no_redis_pool_or_breaker_admission(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def forbidden(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("a scrape reached Redis, the pool or the breaker's admission")

    for owner, name in (
        (redis_cache, "_client"),
        (rate_limit, "get_redis"),
        (worker, "get_redis"),
        (session, "get_pool"),
        (redis_cache._breaker, "admit"),
        (events, "get_redis"),
        (events, "get_cache_redis"),
        (events, "get_pubsub_redis"),
        (events._CommandPool, "get_connection"),
        (events._FailFastPool, "get_connection"),
        (thread_slots.ThreadSlots, "acquire_async"),
        (docker_capacity, "docker_capacity"),
        (openclaw_native_capacity, "native_capacity"),
    ):
        monkeypatch.setattr(owner, name, forbidden)

    text = metrics.render_metrics(
        (
            *redis_cache.metric_families(),
            *rate_limit.metric_families(),
            *worker.metric_families(),
            *docker_capacity.metric_families(),
            *openclaw_native_capacity.metric_families(),
            *thread_slots.metric_families(),
            *events.metric_families(),
            *work_metrics.metric_families(),
        )
    )

    for series in (
        "maraclaw_cache_redis_calls_total",
        "maraclaw_cache_redis_breaker_open",
        "maraclaw_rate_limit_fail_open_total",
        "maraclaw_cache_invalidation_settled_total",
        "maraclaw_cache_invalidation_retried_total",
        "maraclaw_cache_invalidation_fenced_total",
        "maraclaw_cache_invalidation_last_batch_size",
        "maraclaw_docker_lane_running",
        "maraclaw_docker_lane_waiting",
        "maraclaw_docker_lane_refused_total",
        "maraclaw_native_turns_active",
        "maraclaw_native_lanes_waiting",
        "maraclaw_native_lanes_refused_total",
        "maraclaw_thread_slots_running",
        "maraclaw_thread_slots_waiting",
        "maraclaw_thread_slots_refused_total",
        "maraclaw_redis_pool_running",
        "maraclaw_redis_pool_waiting",
        "maraclaw_redis_pool_refused_total",
        "maraclaw_model_call_duration_seconds",
        "maraclaw_model_first_output_seconds",
        "maraclaw_tool_duration_seconds",
        "maraclaw_queue_oldest_due_age_seconds",
        "maraclaw_snapshot_cache_reads_total",
    ):
        assert f"# TYPE {series} " in text


async def test_redis_pool_metrics_distinguish_command_cache_and_pubsub_overload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(events._CommandPool, "ensure_connection", AsyncMock())
    monkeypatch.setattr(events._FailFastPool, "ensure_connection", AsyncMock())
    command = events._CommandPool(max_connections=1, timeout=10)
    cache = events._FailFastPool(max_connections=1)
    pubsub = events._PubSubPool(max_connections=1)
    for name, pool in (("_redis_client", command), ("_cache_redis_client", cache), ("_pubsub_redis_client", pubsub)):
        monkeypatch.setattr(events, name, redis.Redis.from_pool(pool))

    def samples() -> dict[str, int]:
        return {
            label: int(value)
            for line in metrics.render(events.metric_families()).splitlines()
            if not line.startswith("#")
            for label, value in (line.rsplit(" ", 1),)
        }

    before = samples()
    held = [await pool.get_connection() for pool in (command, cache, pubsub)]
    queued = asyncio.Event()

    async def checkout() -> None:
        queued.set()
        connection = await command.get_connection()
        await command.release(connection)

    waiting = asyncio.create_task(checkout())
    await queued.wait()
    command.timeout = 0
    try:
        for pool in (command, cache, pubsub):
            with pytest.raises(events.RedisPoolOverloadError):
                _ = await pool.get_connection()
        live = samples()
        for kind in ("command", "cache", "pubsub"):
            label = f'{{pool="{kind}"}}'
            assert live[f"maraclaw_redis_pool_running{label}"] == 1
            assert live[f"maraclaw_redis_pool_waiting{label}"] == int(kind == "command")
            counter = f"maraclaw_redis_pool_refused_total{label}"
            assert live[counter] == before[counter] + 1
    finally:
        for pool, connection in zip((command, cache, pubsub), held, strict=True):
            await pool.release(connection)
        await waiting
        drained = samples()
        await events.close_redis()
    for kind in ("command", "cache", "pubsub"):
        assert drained[f'maraclaw_redis_pool_running{{pool="{kind}"}}'] == 0
        assert drained[f'maraclaw_redis_pool_waiting{{pool="{kind}"}}'] == 0
