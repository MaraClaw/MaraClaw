"""Database error types and psycopg error mapping."""

from __future__ import annotations

from typing import ClassVar


class DbError(Exception):
    """Base class for application database errors."""

    def __init__(self, message: str, *, orig: BaseException | None = None) -> None:
        super().__init__(message)
        self.orig: BaseException | None = orig


class DbOverloadError(DbError):
    """Retryable database overload; HTTP boundaries answer 503 with ``Retry-After``."""

    retry_after_seconds: ClassVar[int] = 5

    def __init__(self, message: str = "database overloaded", *, orig: BaseException | None = None) -> None:
        super().__init__(message, orig=orig)


class PoolCheckoutTimeoutError(DbOverloadError):
    """Raised when no pooled connection became available within ``DATABASE_POOL_TIMEOUT``."""

    def __init__(
        self, message: str = "database connection pool timed out", *, orig: BaseException | None = None
    ) -> None:
        super().__init__(message, orig=orig)


class PoolQueueFullError(DbOverloadError):
    """Raised when the pool's wait queue (``DATABASE_POOL_MAX_WAITING``) is full, so the request is refused at once."""

    def __init__(
        self, message: str = "database connection queue is full", *, orig: BaseException | None = None
    ) -> None:
        super().__init__(message, orig=orig)


class QueryCanceledError(DbOverloadError):
    """Raised when the server cancels a statement (``statement_timeout`` or a cancel request)."""

    def __init__(self, message: str = "database statement canceled", *, orig: BaseException | None = None) -> None:
        super().__init__(message, orig=orig)


class LockNotAvailableError(DbError):
    """Raised when a requested row lock cannot be acquired immediately."""

    def __init__(self, message: str = "lock not available", *, orig: BaseException | None = None) -> None:
        super().__init__(message, orig=orig)


class LockWaitTimeoutError(LockNotAvailableError, DbOverloadError):
    """A request's row-lock wait hit ``lock_timeout``.

    Still a ``LockNotAvailableError``, so NOWAIT callers that treat SQLSTATE 55P03 as busy keep their handling; an
    HTTP boundary that lets it through answers 503 with ``Retry-After`` like any other overload.
    """

    def __init__(self, message: str = "database lock wait timed out", *, orig: BaseException | None = None) -> None:
        super().__init__(message, orig=orig)


class UniqueViolationError(DbError):
    """Raised when a unique constraint is violated."""

    def __init__(
        self,
        message: str = "unique constraint violated",
        *,
        constraint: str | None = None,
        orig: BaseException | None = None,
    ) -> None:
        super().__init__(message, orig=orig)
        self.constraint: str | None = constraint


class ForeignKeyViolationError(DbError):
    """Raised when a foreign key constraint is violated."""

    def __init__(
        self,
        message: str = "foreign key constraint violated",
        *,
        constraint: str | None = None,
        orig: BaseException | None = None,
    ) -> None:
        super().__init__(message, orig=orig)
        self.constraint: str | None = constraint


class CheckViolationError(DbError):
    """Raised when a check constraint is violated."""

    def __init__(
        self,
        message: str = "check constraint violated",
        *,
        constraint: str | None = None,
        orig: BaseException | None = None,
    ) -> None:
        super().__init__(message, orig=orig)
        self.constraint: str | None = constraint


# PostgreSQL gives a ``lock_timeout`` expiry and a NOWAIT refusal the same SQLSTATE (55P03). Only ProcessInterrupts() in
# src/backend/tcop/postgres.c raises it for an expired timeout; a NOWAIT refusal comes from the lock code. The report's
# source function (libpq PG_DIAG_SOURCE_FUNCTION) is never translated, while the message follows the server's
# ``lc_messages``, so the source function decides. The English message is the fallback only for a server answer that
# carries no source function (a proxy that strips it).
_LOCK_TIMEOUT_SOURCE_FUNCTION = "ProcessInterrupts"
_LOCK_TIMEOUT_MESSAGE = "canceling statement due to lock timeout"


def _is_lock_timeout(source_function: str | None, message_primary: str | None) -> bool:
    if source_function is None:
        return message_primary == _LOCK_TIMEOUT_MESSAGE
    return source_function == _LOCK_TIMEOUT_SOURCE_FUNCTION


def _constraint_name(exc: object) -> str | None:
    from app.core.json_types import object_attr

    diag = object_attr(exc, "diag")
    if diag is None:
        return None
    name = object_attr(diag, "constraint_name")
    return str(name) if name else None


def overload_error(exc: BaseException) -> DbOverloadError | None:
    """Return the typed overload error for ``exc``, or None when it is not an overload.

    Recognises a checkout ``PoolTimeout``, a full wait queue (``TooManyRequests``), a server ``QueryCanceled`` and a
    ``lock_timeout`` expiry, raw or as ``DbError.orig``, so callers that bypass :func:`map_psycopg_error` (commit,
    rollback, direct ``get_pool().connection()``) classify the same way.
    """
    if isinstance(exc, DbOverloadError):
        return exc
    from psycopg import errors as pg_errors
    from psycopg_pool import PoolTimeout, TooManyRequests

    source = exc.orig if isinstance(exc, DbError) else exc
    if isinstance(source, PoolTimeout):
        return PoolCheckoutTimeoutError(orig=source)
    if isinstance(source, TooManyRequests):
        return PoolQueueFullError(orig=source)
    if isinstance(source, pg_errors.QueryCanceled):
        return QueryCanceledError(orig=source)
    if isinstance(source, pg_errors.LockNotAvailable) and _is_lock_timeout(
        source.diag.source_function, source.diag.message_primary
    ):
        return LockWaitTimeoutError(orig=source)
    return None


def map_psycopg_error(exc: BaseException) -> DbError:
    """Map a psycopg exception to a typed application error."""
    # Import lazily so modules can load even if binary import is deferred in tests.
    from psycopg import errors as pg_errors

    overload = overload_error(exc)
    if overload is not None:
        return overload
    if isinstance(exc, pg_errors.LockNotAvailable):
        return LockNotAvailableError(orig=exc)
    if isinstance(exc, pg_errors.UniqueViolation):
        return UniqueViolationError(constraint=_constraint_name(exc), orig=exc)
    # PostgreSQL 18 reports a RESTRICT foreign key as restrict_violation (23001), not 23503.
    if isinstance(exc, (pg_errors.ForeignKeyViolation, pg_errors.RestrictViolation)):
        return ForeignKeyViolationError(constraint=_constraint_name(exc), orig=exc)
    if isinstance(exc, pg_errors.CheckViolation):
        return CheckViolationError(constraint=_constraint_name(exc), orig=exc)
    if isinstance(exc, pg_errors.Error):
        # The whole text goes on with a detail that quotes the refused row, and this one is logged and shown.
        return DbError(exc.diag.message_primary or str(exc) or exc.__class__.__name__, orig=exc)
    return DbError(str(exc) or exc.__class__.__name__, orig=exc)
