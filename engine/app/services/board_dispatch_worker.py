"""One bounded pass of the board dispatch queue, run by the worker role's recovery supervisor."""

from collections.abc import Callable

from app.dao.board_dispatch_dao import board_dispatch_dao
from app.runtime.tasks import loop_progress
from app.services.board_dispatch import POLICY, process_dispatch, utc_now
from app.services.board_dispatch_end import fail_exhausted
from app.services.queue_age import publish_queue_age


async def run_pass(draining: Callable[[], bool] = lambda: False) -> None:
    """Fail the dispatches out of attempts, then claim one and work it; an idle pass returns at once.

    A draining worker claims nothing. What is claimed was accepted in an earlier request, possibly by a process that
    has since stopped: its lease lapses and any worker settles it from the effects already confirmed. The run is exempt
    from the loop's progress budget, which its own lease and deadline replace.
    """
    if draining():
        return
    await fail_exhausted(utc_now())
    if draining():
        return
    claim = await board_dispatch_dao.claim(POLICY, now=utc_now())
    await publish_queue_age(
        "board_dispatch", 0 if claim is None else 1, lambda: board_dispatch_dao.oldest_due(POLICY, now=utc_now())
    )
    if claim is None:
        return
    with loop_progress().exempt(restart_on_error=False):
        await process_dispatch(claim)
