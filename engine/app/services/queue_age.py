"""How long the oldest due row of a durable queue has waited, published by the worker that polls the queue."""

from collections.abc import Awaitable, Callable
from datetime import datetime

from psycopg import Error as PsycopgError

from app.config import get_settings
from app.core.logging import logger
from app.core.work_metrics import QueueName, record_oldest_due
from app.db.errors import DbError


async def publish_queue_age(queue: QueueName, claimed: int, read: Callable[[], Awaitable[datetime | None]]) -> None:
    """Record the oldest due time of ``queue`` after a claim; ``claimed`` 0 means no backlog and needs no query.

    Call it after the claim, so the row about to be worked is no longer due. Nothing runs while no scrape is served
    (``METRICS_TOKEN`` unset), and a failed read keeps the last value instead of failing the worker's pass.
    """
    if not get_settings().METRICS_TOKEN:
        return
    if not claimed:
        record_oldest_due(queue, None)
        return
    try:
        due = await read()
    except (DbError, PsycopgError, OSError) as error:
        logger.warning("[QueueAge] {} sample failed: {}", queue, type(error).__name__)
        return
    record_oldest_due(queue, due)
