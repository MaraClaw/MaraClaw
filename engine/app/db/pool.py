"""Async connection pool lifecycle for psycopg3."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import partial
from typing import Literal
from weakref import WeakSet

from psycopg import AsyncConnection
from psycopg.conninfo import conninfo_to_dict
from psycopg.rows import DictRow, dict_row
from psycopg_pool import AsyncConnectionPool as PsycopgPool
from psycopg_pool.abc import AsyncConninfoParam

from app.config import get_settings
from app.core.logging import logger
from app.db import transaction_pool
from app.db.connection import DbConnection
from app.db.errors import DbError
from app.db.measured_pool import MeasuredPool as AsyncConnectionPool
from app.db.types import configure_connection
from app.db.url import normalize_psycopg_conninfo
from app.process_roles import parse_process_roles

type EnginePool = PsycopgPool[AsyncConnection[DictRow]]

type PoolConfigure = Callable[[AsyncConnection[DictRow]], Awaitable[None]]

_pool: EnginePool | None = None
_durable: tuple[EnginePool, EnginePool] | None = None
# Connections of the main pool whose session currently carries a request lock_timeout; only these need the reset.
_request_lock_timeout_set: WeakSet[AsyncConnection[DictRow]] = WeakSet()


@dataclass(frozen=True, slots=True)
class SessionLimits:
    """Server-side session limits, in milliseconds, applied to every connection of both pools."""

    statement_timeout_ms: int
    idle_in_transaction_session_timeout_ms: int


def _pool_configure(limits: SessionLimits) -> PoolConfigure:
    """Build the one ``configure`` hook shared by the main and durable pools.

    The hook commits, so psycopg_pool never sees the connection left in a transaction and discards it. The limits are
    session-level and survive the rollback the pool performs on every return, so reused checkouts keep them too.
    """

    async def configure(conn: AsyncConnection[DictRow]) -> None:
        configure_connection(conn)
        await conn.execute(
            "SELECT set_config('statement_timeout', %(statement)s, false), "
            "set_config('idle_in_transaction_session_timeout', %(idle)s, false)",
            {
                "statement": str(limits.statement_timeout_ms),
                "idle": str(limits.idle_in_transaction_session_timeout_ms),
            },
        )
        await conn.commit()

    return configure


async def set_request_lock_timeout(db: DbConnection, timeout_ms: int) -> None:
    """Survive request flushes via a direct session setting or a lazy limit per proxied transaction."""
    if isinstance(db.raw, transaction_pool.RequestConnection):
        db.raw.request_lock_ms = timeout_ms
        return
    await db.execute("SELECT set_config('lock_timeout', %(ms)s, false)", {"ms": str(timeout_ms)})
    _request_lock_timeout_set.add(db.raw)


async def _reset_request_lock_timeout(conn: AsyncConnection[DictRow]) -> None:
    """A proxy checkout only needs its local marker cleared. RESET applies to direct sessions only."""
    if isinstance(conn, transaction_pool.RequestConnection):
        conn.request_lock_ms = 0
        return
    if conn not in _request_lock_timeout_set:
        return
    _request_lock_timeout_set.discard(conn)
    await conn.set_autocommit(True)
    try:
        await conn.execute("RESET lock_timeout")
    finally:
        await conn.set_autocommit(False)


def _session_limits() -> SessionLimits:
    settings = get_settings()
    return SessionLimits(
        statement_timeout_ms=settings.DATABASE_STATEMENT_TIMEOUT_MS,
        idle_in_transaction_session_timeout_ms=settings.DATABASE_IDLE_IN_TRANSACTION_SESSION_TIMEOUT_MS,
    )


def get_pool() -> EnginePool:
    """Return the process-global pool, or raise if not initialized."""
    if _pool is None:
        raise RuntimeError("psycopg pool is not initialized; call init_pool() during startup")
    return _pool


def _connection_kwargs(conninfo: AsyncConninfoParam, role: str, pool: Literal["main", "durable"]) -> dict[str, object]:
    """Tag sessions at startup without overriding an operator's explicit connection name."""
    roles = ",".join(sorted(parse_process_roles(role)))
    kwargs: dict[str, object] = {"autocommit": False, "row_factory": dict_row}
    if isinstance(conninfo, str) and "application_name" not in conninfo_to_dict(conninfo):
        kwargs["application_name"] = f"maraclaw:{roles}:{pool}"
    return kwargs


async def init_pool(
    *,
    conninfo: str | None = None,
    min_size: int | None = None,
    max_size: int | None = None,
    pool_timeout: float | None = None,
) -> EnginePool:
    """Create and open the global async connection pool."""
    global _pool, _durable
    if _pool is not None:
        return _pool

    settings = get_settings()
    info = normalize_psycopg_conninfo(conninfo or settings.DATABASE_URL)
    pool_min = min_size if min_size is not None else settings.DATABASE_POOL_MIN_SIZE
    pool_max = max_size if max_size is not None else settings.DATABASE_POOL_MAX_SIZE
    wait_timeout = pool_timeout if pool_timeout is not None else settings.DATABASE_POOL_TIMEOUT
    max_waiting = settings.DATABASE_POOL_MAX_WAITING

    if pool_min < 0:
        raise ValueError("DATABASE_POOL_MIN_SIZE must be >= 0")
    if pool_max < 1 or pool_max < pool_min:
        raise ValueError("DATABASE_POOL_MAX_SIZE must be >= 1 and >= min size")

    max_idle = float(getattr(settings, "DATABASE_POOL_MAX_IDLE", 600.0) or 600.0)
    max_lifetime = float(getattr(settings, "DATABASE_POOL_MAX_LIFETIME", 1800.0) or 1800.0)

    limits = _session_limits()
    proxy = getattr(settings, "DATABASE_POOL_MODE", "direct") == "transaction"
    kwargs = _connection_kwargs(info, settings.PROCESS_ROLE, "main")
    if proxy:
        durable_info = transaction_pool.durable_conninfo(info, settings.DATABASE_PGBOUNCER_DURABLE_DATABASE)
        main_pool = partial(AsyncConnectionPool, connection_class=transaction_pool.RequestConnection)
        kwargs.update(prepare_threshold=None, connect_timeout=5, cursor_factory=transaction_pool.RequestCursor)
    else:
        durable_info = None
        main_pool = AsyncConnectionPool

    # Do not subscript the constructor: tests replace AsyncConnectionPool with a
    # non-generic FakePool that raises TypeError on __class_getitem__.
    pool: EnginePool = main_pool(
        conninfo=info,
        min_size=pool_min,
        max_size=pool_max,
        timeout=wait_timeout,
        max_waiting=max_waiting,
        open=False,
        configure=transaction_pool.configure_proxy if proxy else _pool_configure(limits),
        check=_check_pooled_connection,
        reset=_reset_request_lock_timeout,
        kwargs=kwargs,
        name="maraclaw",
        max_idle=max_idle,
        max_lifetime=max_lifetime,
    )
    if durable_info is None:
        await pool.open()
    else:
        durable = _build_durable_pool(pool, durable_info)
        await transaction_pool.open_verified(pool, durable, limits)
        _durable = (pool, durable)
    _pool = pool
    logger.info(
        f"[db] psycopg pool opened min={pool_min} max={pool_max} timeout={wait_timeout}s max_waiting={max_waiting} "
        f"max_idle={max_idle}s max_lifetime={max_lifetime}s statement_timeout={limits.statement_timeout_ms}ms "
        f"idle_in_transaction_session_timeout={limits.idle_in_transaction_session_timeout_ms}ms"
    )
    return pool


async def _check_pooled_connection(conn: AsyncConnection[DictRow]) -> None:
    """Reject already-closed sockets without a checkout-time ``SELECT 1``."""
    if conn.closed:
        raise OSError("psycopg connection is closed")


def _build_durable_pool(source: EnginePool, proxy_info: str | None = None) -> EnginePool:
    settings = get_settings()
    info = proxy_info or source.conninfo
    kwargs = _connection_kwargs(info, settings.PROCESS_ROLE, "durable")
    if proxy_info is not None:
        kwargs.update(prepare_threshold=None, connect_timeout=5)
    return AsyncConnectionPool(
        conninfo=info,
        min_size=0,
        max_size=settings.DATABASE_DURABLE_POOL_MAX_SIZE,
        timeout=settings.DATABASE_DURABLE_POOL_TIMEOUT,
        max_waiting=settings.DATABASE_DURABLE_POOL_MAX_WAITING,
        open=False,
        configure=transaction_pool.configure_proxy if proxy_info is not None else _pool_configure(_session_limits()),
        check=_check_pooled_connection,
        kwargs=kwargs,
        name="maraclaw-durable",
        max_idle=source.max_idle,
        max_lifetime=source.max_lifetime,
    )


async def durable_pool() -> EnginePool:
    """Second pool on the process database for commits that must not join a request transaction.

    A request holding a connection of the main pool may wait here; nothing holding a connection of this pool waits
    on the main pool, so a saturated request pool cannot starve it. Direct mode opens it on first use; transaction
    mode opens and verifies its separate alias at startup. Size, queue and timeout are independent of the main pool's.
    """
    global _durable
    try:
        source = get_pool()
    except RuntimeError as exc:
        raise DbError("database pool is not initialized", orig=exc) from exc
    held = _durable
    if held is None or held[0] is not source:
        pool = _build_durable_pool(source)
        _durable = (source, pool)
        if held is not None:
            await held[1].close()
    else:
        pool = held[1]
    await pool.open()
    return pool


async def close_pool() -> None:
    """Close the global pool if open."""
    global _pool, _durable
    if _durable is not None:
        durable, _durable = _durable[1], None
        await durable.close()
    if _pool is None:
        return
    await _pool.close()
    _pool = None
    logger.info("[db] psycopg pool closed")


async def ping_pool() -> bool:
    """Return True when the pool can run ``SELECT 1``."""
    from app.core.json_types import int_from_row

    pool = get_pool()
    async with pool.connection() as conn:
        db = DbConnection(conn)
        return int_from_row(await db.fetchval("SELECT 1")) == 1


@dataclass(frozen=True, slots=True)
class PoolStats:
    """One pool's saturation: the first four fields are the moment of the read, the rest count since the pool opened."""

    name: str
    max_size: int
    size: int
    available: int
    requests_waiting: int
    requests: int
    requests_queued: int
    requests_errors: int
    requests_wait_ms: int
    connection_attempts: int = 0
    connections_ms: int = 0
    connections_errors: int = 0
    connections_lost: int = 0
    returns_bad: int = 0


def _read_stats(name: str, pool: EnginePool) -> PoolStats:
    stats = pool.get_stats()
    return PoolStats(
        name=name,
        max_size=stats["pool_max"],
        size=stats["pool_size"],
        available=stats["pool_available"],
        requests_waiting=stats["requests_waiting"],
        requests=stats.get("requests_num", 0),
        requests_queued=stats.get("requests_queued", 0),
        requests_errors=stats.get("requests_errors", 0),
        requests_wait_ms=stats.get("requests_wait_ms", 0),
        connection_attempts=stats.get("connections_num", 0),
        connections_ms=stats.get("connections_ms", 0),
        connections_errors=stats.get("connections_errors", 0),
        connections_lost=stats.get("connections_lost", 0),
        returns_bad=stats.get("returns_bad", 0),
    )


def pool_stats() -> tuple[PoolStats, ...]:
    """Saturation of the request pool and, once something opened it, the durable pool; empty before ``init_pool``.

    Each reading is the pool's own in-memory ``get_stats()``: no connection is checked out and no lock is taken, so a
    scrape never queues behind the saturation it reports.
    """
    readings: list[PoolStats] = []
    if _pool is not None:
        readings.append(_read_stats("main", _pool))
    if _durable is not None:
        readings.append(_read_stats("durable", _durable[1]))
    return tuple(readings)


def reset_pool_for_tests() -> None:
    """Clear the module-global pool reference without closing (tests only)."""
    global _pool, _durable
    _pool = None
    _durable = None
