"""Durable pool admission and per-role connection names: the settings, the pools built from them and the live queue.

The offline cases load the real ``Settings`` from an isolated environment and record how each pool is built; the live
ones open both pools on ``MARACLAW_TEST_POSTGRES_DSN`` and are skipped without it.
"""

from __future__ import annotations

import os
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterator, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager

import anyio
import anyio.lowlevel
import pytest
from psycopg.conninfo import make_conninfo
from psycopg_pool import PoolTimeout, TooManyRequests
from pydantic import ValidationError

from app.config import Settings
from app.db import pool as pool_module
from app.db.connection import DbConnection
from app.db.errors import PoolCheckoutTimeoutError, PoolQueueFullError, overload_error
from app.db.pool import EnginePool
from app.db.session import durable_transaction
from app.process_roles import InvalidProcessRoleError
from app.services.storage_runtime.quota_errors import StorageAccountingUnavailableError
from app.services.storage_runtime.quota_ledger import ledger_tx

_ENV_NAMES = (
    "DATABASE_URL",
    "DATABASE_POOL_MODE",
    "DATABASE_POOL_MIN_SIZE",
    "DATABASE_POOL_MAX_SIZE",
    "DATABASE_POOL_TIMEOUT",
    "DATABASE_POOL_MAX_WAITING",
    "DATABASE_DURABLE_POOL_MAX_SIZE",
    "DATABASE_DURABLE_POOL_MAX_WAITING",
    "DATABASE_DURABLE_POOL_TIMEOUT",
    "PROCESS_ROLE",
)
_OTHER = "postgresql://u:p@other.example/db"

type Deploy = Callable[[Mapping[str, str]], Settings]
type OpenPools = Callable[[Mapping[str, str]], Awaitable[tuple[EnginePool, EnginePool]]]


@pytest.fixture
def deploy(monkeypatch: pytest.MonkeyPatch) -> Deploy:
    """Load the real ``Settings`` a deployment with this environment gets (no dotenv file) into the pool module."""

    def apply(env: Mapping[str, str]) -> Settings:
        for name in _ENV_NAMES:
            monkeypatch.delenv(name, raising=False)
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        settings = Settings.model_validate({"_env_file": None})
        monkeypatch.setattr(pool_module, "get_settings", lambda: settings)
        return settings

    return apply


@pytest.fixture
def built(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[EnginePool]]:
    """Record real pool configuration without opening network connections."""
    pools: list[EnginePool] = []

    async def record_open(pool: EnginePool) -> None:
        pools.append(pool)

    pool_module.reset_pool_for_tests()
    monkeypatch.setattr(pool_module.AsyncConnectionPool, "open", record_open)
    yield pools
    pool_module.reset_pool_for_tests()


def test_durable_admission_defaults_leave_the_sizing_alone(deploy: Deploy) -> None:
    settings = deploy({})

    assert (settings.DATABASE_DURABLE_POOL_MAX_WAITING, settings.DATABASE_DURABLE_POOL_TIMEOUT) == (16, 5.0)
    assert (settings.DATABASE_POOL_MAX_SIZE, settings.DATABASE_DURABLE_POOL_MAX_SIZE) == (30, 4)


def test_durable_admission_accepts_its_inclusive_bounds(deploy: Deploy) -> None:
    smallest = deploy({"DATABASE_DURABLE_POOL_MAX_WAITING": "1", "DATABASE_DURABLE_POOL_TIMEOUT": "0.001"})
    assert (smallest.DATABASE_DURABLE_POOL_MAX_WAITING, smallest.DATABASE_DURABLE_POOL_TIMEOUT) == (1, 0.001)
    assert deploy({"DATABASE_DURABLE_POOL_MAX_WAITING": "100000"}).DATABASE_DURABLE_POOL_MAX_WAITING == 100000


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("DATABASE_DURABLE_POOL_MAX_WAITING", "0"),
        ("DATABASE_DURABLE_POOL_MAX_WAITING", "-1"),
        ("DATABASE_DURABLE_POOL_MAX_WAITING", "100001"),
        ("DATABASE_DURABLE_POOL_TIMEOUT", "0"),
        ("DATABASE_DURABLE_POOL_TIMEOUT", "-0.5"),
        ("DATABASE_DURABLE_POOL_TIMEOUT", "inf"),
        ("DATABASE_DURABLE_POOL_TIMEOUT", "nan"),
    ],
)
def test_durable_admission_refuses_a_queue_or_wait_without_a_bound(deploy: Deploy, name: str, value: str) -> None:
    with pytest.raises(ValidationError):
        deploy({name: value})


@pytest.mark.parametrize(
    ("env", "main_admission", "durable_admission"),
    [
        pytest.param({}, (30.0, 60), (5.0, 16), id="defaults"),
        pytest.param(
            {
                "DATABASE_POOL_TIMEOUT": "45",
                "DATABASE_POOL_MAX_WAITING": "40",
                "DATABASE_DURABLE_POOL_TIMEOUT": "0.5",
                "DATABASE_DURABLE_POOL_MAX_WAITING": "3",
            },
            (45.0, 40),
            (0.5, 3),
            id="configured",
        ),
    ],
)
async def test_each_pool_waits_and_queues_by_its_own_settings(
    deploy: Deploy,
    built: list[EnginePool],
    env: Mapping[str, str],
    main_admission: tuple[float, int],
    durable_admission: tuple[float, int],
) -> None:
    deploy(env)

    await pool_module.init_pool()
    await pool_module.durable_pool()

    main, durable = built
    assert (main.timeout, main.max_waiting) == main_admission
    assert (durable.timeout, durable.max_waiting) == durable_admission


async def test_explicit_init_pool_arguments_win_and_the_durable_pool_keeps_its_own_wait(
    deploy: Deploy, built: list[EnginePool]
) -> None:
    deploy({"DATABASE_POOL_MIN_SIZE": "5", "DATABASE_POOL_MAX_SIZE": "9"})

    await pool_module.init_pool(conninfo=_OTHER, min_size=1, max_size=3, pool_timeout=2.0)
    await pool_module.durable_pool()

    main, durable = built
    assert (main.conninfo, main.min_size, main.max_size, main.timeout) == (_OTHER, 1, 3, 2.0)
    assert (durable.conninfo, durable.timeout) == (_OTHER, 5.0)


@pytest.mark.parametrize(
    ("env", "min_size", "max_size", "message"),
    [
        pytest.param({"DATABASE_POOL_MIN_SIZE": "-1"}, None, None, "MIN_SIZE must be >= 0", id="negative-min"),
        pytest.param(
            {"DATABASE_POOL_MAX_SIZE": "0", "DATABASE_POOL_MIN_SIZE": "0"}, None, None, "MAX_SIZE", id="no-max"
        ),
        pytest.param({"DATABASE_POOL_MAX_SIZE": "1"}, None, None, "and >= min size", id="default-min-above-max"),
        pytest.param({}, 5, 3, "and >= min size", id="explicit-min-above-max"),
    ],
)
async def test_init_pool_still_refuses_impossible_sizes(
    deploy: Deploy,
    built: list[EnginePool],
    env: Mapping[str, str],
    min_size: int | None,
    max_size: int | None,
    message: str,
) -> None:
    deploy(env)

    with pytest.raises(ValueError, match=message):
        await pool_module.init_pool(min_size=min_size, max_size=max_size)

    assert built == []


@pytest.mark.parametrize(
    ("role", "roles"),
    [
        pytest.param(None, "all", id="unset"),
        pytest.param("", "all", id="blank"),
        pytest.param("api", "api", id="single"),
        pytest.param(" Worker , API,api ", "api,worker", id="messy-and-repeated"),
        pytest.param("worker,all", "all", id="all-absorbs"),
        pytest.param("connector,worker,bootstrap,api", "api,bootstrap,connector,worker", id="every-role"),
    ],
)
async def test_each_pool_names_its_connections_for_the_normalized_roles(
    deploy: Deploy, built: list[EnginePool], role: str | None, roles: str
) -> None:
    deploy({} if role is None else {"PROCESS_ROLE": role})

    await pool_module.init_pool()
    await pool_module.durable_pool()

    main, durable = built
    assert (main.name, durable.name) == ("maraclaw", "maraclaw-durable")
    assert isinstance(main.kwargs, dict)
    assert isinstance(durable.kwargs, dict)
    assert main.kwargs["application_name"] == f"maraclaw:{roles}:main"
    assert durable.kwargs["application_name"] == f"maraclaw:{roles}:durable"
    # PostgreSQL cuts a name at 63 bytes, which would drop the pool suffix that tells the two apart.
    assert len(durable.kwargs["application_name"]) <= 63


@pytest.mark.parametrize(
    "conninfo",
    [
        "postgresql://u:p@db.example/app?application_name=ops-pinned",
        "host=db.example dbname=app application_name='ops pinned'",
    ],
    ids=["url", "keywords"],
)
async def test_an_application_name_in_the_conninfo_is_left_to_the_conninfo(
    deploy: Deploy, built: list[EnginePool], conninfo: str
) -> None:
    deploy({"DATABASE_URL": conninfo})

    await pool_module.init_pool()
    await pool_module.durable_pool()

    assert len(built) == 2
    for pool in built:
        assert pool.conninfo == conninfo
        assert isinstance(pool.kwargs, dict)
        assert "application_name" not in pool.kwargs


async def test_an_unknown_process_role_is_refused_before_a_pool_is_built(
    deploy: Deploy, built: list[EnginePool]
) -> None:
    deploy({"PROCESS_ROLE": "api,gateway"})

    with pytest.raises(InvalidProcessRoleError):
        await pool_module.init_pool()

    assert built == []


@pytest.fixture
def live_dsn() -> str:
    dsn = os.environ.get("MARACLAW_TEST_POSTGRES_DSN", "")
    if not dsn:
        pytest.skip("MARACLAW_TEST_POSTGRES_DSN is required for the real pools")
    return dsn


@pytest.fixture
async def open_pools(deploy: Deploy, live_dsn: str) -> AsyncGenerator[OpenPools]:
    """Open both pools on the live database as a one-connection durable deployment would, then close them."""

    async def open_both(env: Mapping[str, str]) -> tuple[EnginePool, EnginePool]:
        base = {"DATABASE_URL": live_dsn, "DATABASE_POOL_MIN_SIZE": "1", "DATABASE_DURABLE_POOL_MAX_SIZE": "1"}
        deploy({**base, **env})
        return await pool_module.init_pool(), await pool_module.durable_pool()

    pool_module.reset_pool_for_tests()
    yield open_both
    await pool_module.close_pool()
    pool_module.reset_pool_for_tests()


async def _application_name(pool: EnginePool) -> str:
    async with pool.connection() as raw:
        return str(await DbConnection(raw).fetchval("SHOW application_name"))


async def _begin(transaction: AbstractAsyncContextManager[object]) -> None:
    async with transaction:
        pass


@asynccontextmanager
async def _holding_durable(durable: EnginePool, queued: int = 0) -> AsyncGenerator[list[anyio.Event]]:
    """Keep the durable pool's only connection checked out, with ``queued`` commits waiting behind it, for the block.

    Yields one event per waiting commit; each is set once that commit got its turn after the block ended.
    """
    holding, release = anyio.Event(), anyio.Event()
    turns = [anyio.Event() for _ in range(queued)]

    async def hold() -> None:
        async with durable_transaction():
            holding.set()
            await release.wait()

    async def wait_for_turn(turn: anyio.Event) -> None:
        async with durable_transaction():
            turn.set()

    async with anyio.create_task_group() as group:
        try:
            group.start_soon(hold)
            with anyio.fail_after(5):
                await holding.wait()
            for turn in turns:
                group.start_soon(wait_for_turn, turn)
            with anyio.fail_after(5):
                while durable.get_stats()["requests_waiting"] < queued:
                    await anyio.lowlevel.checkpoint()
            yield turns
        finally:
            release.set()


@pytest.mark.parametrize(
    ("role", "roles", "sizes"),
    [("worker, API", "api,worker", (2, 7, 3)), ("connector", "connector", (0, 1, 1))],
)
async def test_live_sessions_carry_the_name_of_their_role_and_pool(
    open_pools: OpenPools, role: str, roles: str, sizes: tuple[int, int, int]
) -> None:
    minimum, maximum, durable_maximum = sizes
    main, durable = await open_pools(
        {
            "PROCESS_ROLE": role,
            "DATABASE_POOL_MIN_SIZE": str(minimum),
            "DATABASE_POOL_MAX_SIZE": str(maximum),
            "DATABASE_DURABLE_POOL_MAX_SIZE": str(durable_maximum),
        }
    )

    assert (main.min_size, main.max_size, durable.max_size) == sizes
    assert durable.min_size == 0
    assert await _application_name(main) == f"maraclaw:{roles}:main"
    assert await _application_name(durable) == f"maraclaw:{roles}:durable"


async def test_live_sessions_keep_an_application_name_the_conninfo_sets(open_pools: OpenPools, live_dsn: str) -> None:
    main, durable = await open_pools({"DATABASE_URL": make_conninfo(live_dsn, application_name="ops-pinned")})

    assert [await _application_name(main), await _application_name(durable)] == ["ops-pinned"] * 2


async def test_a_full_durable_queue_refuses_the_next_commit_at_once_and_the_pool_recovers(
    open_pools: OpenPools,
) -> None:
    # Given a durable pool of one connection and one waiting place: the connection held and the place taken.
    main, durable = await open_pools({"DATABASE_DURABLE_POOL_MAX_WAITING": "1"})
    async with _holding_durable(durable, queued=1) as (queued,):
        # When another commit, or the storage ledger, needs a durable transaction.
        with anyio.fail_after(2):
            with pytest.raises(TooManyRequests) as refused:
                await _begin(durable_transaction())
            with pytest.raises(StorageAccountingUnavailableError):
                await _begin(ledger_tx())
        # Then it is refused at once as an overload, the request pool still serves and the waiting commit is untouched.
        assert isinstance(overload_error(refused.value), PoolQueueFullError)
        async with main.connection() as raw:
            await raw.execute("SELECT 1")
        assert not queued.is_set()
    # And when the holder lets go the waiting commit gets its turn and the next one needs no wait.
    assert queued.is_set()
    async with durable_transaction() as db:
        assert await db.fetchval("SELECT 1") == 1
    assert durable.get_stats()["requests_waiting"] == 0


async def test_a_waiting_commit_gives_up_at_the_durable_timeout_and_the_pool_recovers(open_pools: OpenPools) -> None:
    # Given a durable timeout far below the request pool's, and the durable pool's only connection held.
    _, durable = await open_pools({"DATABASE_POOL_TIMEOUT": "60", "DATABASE_DURABLE_POOL_TIMEOUT": "0.3"})
    async with _holding_durable(durable):
        # When a commit, then the storage ledger, waits for it.
        start = anyio.current_time()
        with anyio.fail_after(3):
            with pytest.raises(PoolTimeout) as expired:
                await _begin(durable_transaction())
            with pytest.raises(StorageAccountingUnavailableError):
                await _begin(ledger_tx())
        # Then each gave up after the durable timeout, as an overload, not after the request pool's.
        assert anyio.current_time() - start >= 0.5
        assert isinstance(overload_error(expired.value), PoolCheckoutTimeoutError)
    # And once the holder lets go the next commit needs no wait.
    async with durable_transaction() as db:
        assert await db.fetchval("SELECT 1") == 1
    assert durable.get_stats()["requests_waiting"] == 0
