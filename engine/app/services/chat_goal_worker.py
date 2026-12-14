"""Recovery of accepted chat `/goal` commands whose accepting process stopped before it finished them.

``run_pass`` is one bounded pass for the runtime's recovery supervisor, which owns the loop, the pacing and shutdown.
A command is due when no live attempt holds it: its process stopped (the hold lapsed) or an attempt failed and gave
it back. It is finished from the last step it saved, inline, so a pass that returns has nothing left running.
"""

import time
from collections.abc import Callable
from typing import Final

from psycopg import Error as PsycopgError

from app.core.logging import logger
from app.dao.chat_goal_operation_dao import chat_goal_operation_dao
from app.db.errors import DbError
from app.records.chat_goal_operation import GOAL_HOLD_SECONDS, GoalHoldLostError
from app.runtime.tasks import capped_backoff
from app.services.chat_goal import recover_goal_operation

# At most this many commands a pass, and none taken once the slice is spent. The worst command is a pause of a full
# agent: up to `concurrent_task_goals` (3 on Ultra) stops of `STOP_DEADLINE_SECONDS` (20 s) each.
RECOVERY_BATCH: Final = 20
RECOVERY_SLICE_SECONDS: Final = 20.0


async def run_pass(draining: Callable[[], bool] = lambda: False) -> None:
    """Finish the due commands one at a time, oldest first, then return; an idle pass returns at once.

    Database errors (and the OS errors of a lost connection) propagate to the supervisor. Any other failure of one
    command is logged by type and retried with capped backoff. A publication outage must not discard a saved reply.
    """
    deadline = time.monotonic() + RECOVERY_SLICE_SECONDS
    for _ in range(RECOVERY_BATCH):
        if draining() or time.monotonic() >= deadline:
            return
        hold = await chat_goal_operation_dao.take_due()
        if hold is None:
            return
        try:
            await recover_goal_operation(hold)
        except GoalHoldLostError:
            logger.info("[ChatGoal] Command {} was taken over by another attempt", hold.origin_key)
        except DbError, PsycopgError, OSError:
            raise
        except Exception as error:
            logger.warning("[ChatGoal] Recovering command {} failed: {}", hold.origin_key, type(error).__name__)
            delay = capped_backoff(hold.attempts - 2, base_seconds=GOAL_HOLD_SECONDS, cap_seconds=900)
            await chat_goal_operation_dao.retry_later(hold, delay)
