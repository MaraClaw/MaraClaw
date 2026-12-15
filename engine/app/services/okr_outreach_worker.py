"""One bounded pass of the OKR outreach queue, run by the worker role's recovery supervisor."""

from collections.abc import Callable

from app.dao.okr_outreach_dao import okr_outreach_dao
from app.runtime.tasks import loop_progress
from app.services.okr_outreach import POLICY, process_batch, utc_now
from app.services.okr_outreach_notice import sync_for_targets


async def run_pass(draining: Callable[[], bool] = lambda: False) -> None:
    """Fail the targets out of attempts, then claim one batch and work it; an idle pass returns at once.

    A draining worker claims nothing. What is claimed was accepted in an earlier request, possibly by a process that
    has since stopped: its lease lapses and any worker finishes it from the effects already confirmed. The batch runs
    exempt from the loop's progress budget, which its own lease and deadline replace.
    """
    if draining():
        return
    now = utc_now()
    if exhausted := await okr_outreach_dao.fail_exhausted(POLICY, now=now):
        await sync_for_targets(exhausted)
    if draining() or not (claims := await okr_outreach_dao.claim(POLICY, now=utc_now())):
        return
    with loop_progress().exempt(restart_on_error=False):
        await process_batch(claims)
