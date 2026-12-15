"""Sweep the engine's main pool through GET /api/health on disposable local PostgreSQL."""

import argparse
import json
import math
import os
import re
import sys
from collections.abc import Awaitable, Callable, Sequence
from contextlib import chdir
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from typing import TYPE_CHECKING, LiteralString

import anyio
import httpx
import psycopg
from psycopg.rows import class_row

from scripts.latency_report import percentile

if TYPE_CHECKING:
    from app.core.metrics import Histogram


@dataclass
class Plan:
    dsn: str = field(repr=False)
    sizes: tuple[int, ...] = (5, 10, 15, 20, 30, 40)
    concurrency: int = 48
    requests: int = 1000
    warmup: int = 100
    connection_budget: int = 41


def _sizes(value: str) -> tuple[int, ...]:
    return tuple(int(part) for part in value.split(","))


def parse_plan(argv: Sequence[str]) -> Plan:
    parser = argparse.ArgumentParser(
        description=__doc__, allow_abbrev=False, exit_on_error=False, epilog="Set BENCHMARK_DB_DSN in the environment."
    )
    parser.add_argument("--sizes", type=_sizes, help="comma-separated pool sizes (default: 5,10,15,20,30,40)")
    parser.add_argument("--concurrency", type=int, help="workers per size (default: 48)")
    parser.add_argument("--requests", type=int, help="measured requests per size (default: 1000)")
    parser.add_argument("--warmup", type=int, help="unmeasured requests per size (default: 100)")
    parser.add_argument("--connection-budget", type=int, help="including one observer (default: 41, maximum: 64)")
    plan = Plan(os.environ.get("BENCHMARK_DB_DSN", ""))
    try:
        parser.parse_args(argv, namespace=plan)
    except argparse.ArgumentError:
        parser.error("invalid arguments; see --help and keep the DSN in BENCHMARK_DB_DSN")
    target = re.fullmatch(r"postgresql://[\w.-]+:[\w.-]+@127\.0\.0\.1:([0-9]{1,5})/\w{1,58}_test", plan.dsn, re.ASCII)
    if not target or not 1 <= int(target[1]) <= 65535:
        parser.error("set BENCHMARK_DB_DSN to postgresql://user:password@127.0.0.1:port/name_test (no options)")
    if len(set(plan.sizes)) != len(plan.sizes) or min(plan.sizes) < 1:
        parser.error("--sizes must be distinct positive integers")
    if not max(plan.sizes) + 1 <= plan.connection_budget <= 64:
        parser.error("--connection-budget must cover the largest pool plus one observer and cannot exceed 64")
    if not 1 <= plan.concurrency <= 256 or not 1 <= plan.requests <= 100_000 or not 0 <= plan.warmup <= 10_000:
        parser.error("use 1-256 workers, 1-100000 measured requests and 0-10000 warmup requests")
    return plan


def _buckets(histogram: Histogram) -> dict[float, int]:
    return {
        float(labels["le"]): int(sample.value)
        for sample in histogram.collect().samples
        if (labels := dict(sample.labels)).get("pool") == "main" and "le" in labels
    }


type Report = dict[str, float | None]


async def measure(client: httpx.AsyncClient, plan: Plan, sample: Callable[[], Awaitable[int]]) -> Report:
    from app.core import metrics

    async def batch(count: int) -> list[tuple[int, int]]:
        work = iter(range(count))
        results: list[tuple[int, int]] = []

        async def worker() -> None:
            for _ in work:
                start = perf_counter_ns()
                response = await client.get("/api/health")
                results.append((response.status_code, perf_counter_ns() - start))

        async with anyio.create_task_group() as group:
            for _ in range(min(count, plan.concurrency)):
                group.start_soon(worker)
        return results

    waiters: list[int] = []
    done = anyio.Event()

    async def observe() -> None:
        while not done.is_set():
            waiters.append(await sample())
            with anyio.move_on_after(0.1):
                await done.wait()

    warmup_errors = sum(status != 200 for status, _ in await batch(plan.warmup))
    histograms = {"checkout": metrics.DB_POOL_CHECKOUT_SECONDS, "hold": metrics.DB_POOL_HOLD_SECONDS}
    before = {name: _buckets(histogram) for name, histogram in histograms.items()}
    results: list[tuple[int, int]] = []
    elapsed = 0.0
    async with anyio.create_task_group() as group:
        group.start_soon(observe)
        start = perf_counter_ns()
        results = await batch(plan.requests)
        elapsed = (perf_counter_ns() - start) / 1e9
        done.set()

    if len(results) != plan.requests or elapsed <= 0:
        raise RuntimeError("Incomplete measurement")
    successes = sum(status == 200 for status, _ in results)
    latencies = sorted(duration for _, duration in results)
    report: Report = {
        "requests": plan.requests,
        "concurrency": plan.concurrency,
        "warmup": plan.warmup,
        "warmup_errors": warmup_errors,
        "elapsed_s": elapsed,
        "success_rps": successes / elapsed,
        "error_rate": (plan.requests - successes) / plan.requests,
        "http_503_rate": sum(status == 503 for status, _ in results) / plan.requests,
        "response_p95_ms": percentile(latencies, 95) / 1e6,
        "response_p99_ms": percentile(latencies, 99) / 1e6,
        "lock_samples": len(waiters),
        "max_lock_waiters": max(waiters),
    }
    ok = successes == plan.requests and warmup_errors == 0
    for name, histogram in histograms.items():
        delta = {le: count - before[name].get(le, 0) for le, count in _buckets(histogram).items()}
        total = delta.get(math.inf, 0)
        report[f"{name}_count"] = total
        ok = ok and total == plan.requests
        for p in (95, 99):
            rank = math.ceil(total * p / 100)
            report[f"{name}_p{p}_ms"] = next(
                (le * 1000 for le, count in delta.items() if math.isfinite(le) and 0 < rank <= count), None
            )
    report["ok"] = ok
    return report


@dataclass(frozen=True)
class Reading:
    value: int


async def sweep(plan: Plan) -> int:
    from app.db.pool import close_pool, init_pool, pool_stats
    from app.main import app

    if pool_stats():
        raise SystemExit("Run this benchmark in a fresh process.")
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with (
        await psycopg.AsyncConnection[Reading].connect(
            plan.dsn, autocommit=True, connect_timeout=5, row_factory=class_row(Reading)
        ) as monitor,
        httpx.AsyncClient(transport=transport, base_url="http://benchmark", trust_env=False) as client,
    ):

        async def read(sql: LiteralString) -> int:
            row = await (await monitor.execute(sql)).fetchone()
            if row is None:
                raise RuntimeError("Missing PostgreSQL reading")
            return row.value

        # pg_stat_activity includes this observer. Keep five more ordinary slots free.
        available = await read("""
            SELECT current_setting('max_connections')::int
                 - current_setting('superuser_reserved_connections')::int
                 - coalesce(current_setting('reserved_connections', true)::int, 0)
                 - count(*) AS value FROM pg_stat_activity WHERE backend_type = 'client backend'
        """)
        if max(plan.sizes) + 5 > available:
            raise SystemExit(f"Insufficient ordinary PostgreSQL slots ({available} free; leave five spare).")

        async def lock_waiters() -> int:
            return await read("""
                SELECT count(*) AS value FROM pg_stat_activity
                WHERE datname = current_database() AND wait_event_type = 'Lock'
            """)

        failed = False
        for size in plan.sizes:
            try:
                pool = await init_pool(conninfo=plan.dsn, min_size=size, max_size=size)
                await pool.wait(timeout=10)
                report = await measure(client, plan, lock_waiters)
            finally:
                await close_pool()
            print(json.dumps({"pool_size": size, **report}, allow_nan=False), flush=True)
            failed |= report["ok"] is not True
    return int(failed)


async def run(plan: Plan) -> int:
    with anyio.fail_after(120):
        return await sweep(plan)


if __name__ == "__main__":
    plan = parse_plan(sys.argv[1:])
    # Isolate the CLI before importing the application: Settings checks .env and
    # ../.env, and inherited libpq options (notably PGHOSTADDR) can reroute a DSN.
    with TemporaryDirectory() as root:
        work = Path(root) / "work"
        work.mkdir()
        os.environ.clear()
        os.environ.update(PATH=os.devnull, LOG_LEVEL="ERROR", TMPDIR=root, HOME=root)
        with chdir(work):
            try:
                raise SystemExit(anyio.run(run, plan))
            except Exception as exc:
                raise SystemExit(f"Benchmark failed ({type(exc).__name__}); check the disposable database.") from None
