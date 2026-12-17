"""The engine's half of a bridge rotation: the bridge asks to drain, the engine lets its work finish, then asks it to
close. The bridge's own half is `connectors/zalo_personal/src/sends.ts` and `runtime.ts`."""

from collections.abc import Callable
from time import monotonic
from typing import TYPE_CHECKING, Final, final
from uuid import uuid4

from app.dao.zalo_personal_runtime_dao import interrupted
from app.services.channels.zalo_personal_dispatch_probe import has_unsettled
from app.services.channels.zalo_personal_protocol import CloseReason

if TYPE_CHECKING:
    from app.services.channels.zalo_personal_child import ZaloChild

# A text send settles within 25 s; a file holds a bridge for its 120 s upload plus its 120 s send deadline.
DRAIN_SECONDS: Final = 270.0
# An asked bridge closes at once: its supervisor gives up on a stuck worker after 2 s.
CLOSE_SECONDS: Final = 10.0
# A bridge that closed ends its process within a second; the engine waits this long before it kills one.
EXIT_SECONDS: Final = 3.0


@final
class Retirement:
    """One child's rotation. The bridge opens it with its `drain` frame, the engine asks for the close once nothing is
    in flight, and the bridge ends it with `closed(drained)` and a clean exit. Everything else is a failed drain."""

    def __init__(self, clock: Callable[[], float] = monotonic) -> None:
        self.clock: Callable[[], float] = clock
        self.deadline: float | None = None
        self.requested: bool = False
        self.closed: CloseReason | None = None

    @property
    def active(self) -> bool:
        return self.deadline is not None

    def begin(self) -> None:
        if self.deadline is None:
            self.deadline = self.clock() + DRAIN_SECONDS

    def request(self) -> None:
        self.requested = True
        self.deadline = self.clock() + CLOSE_SECONDS

    def overdue(self) -> bool:
        return self.deadline is not None and self.clock() > self.deadline

    def close(self, reason: CloseReason) -> CloseReason:
        """Record how the bridge closed and return the reason to act on: `drained` counts only after the engine asked
        for it, and an asked bridge that closes with a plain `shutdown` could not finish, so both are the transport
        failures they amount to."""
        if (reason == "drained" and not self.requested) or (reason == "shutdown" and self.requested):
            reason = "transport_failed"
        self.closed = reason
        return reason


async def retire(child: ZaloChild) -> None:
    """One tick of a draining bridge: give up on one that never finishes, ask an idle one to close."""
    retirement = child.retirement
    if retirement.overdue():
        raise BrokenPipeError("zalo_drain_stalled")
    if not retirement.requested and not (child.dispatched or child.media_busy or child.media.transfers):
        retirement.request()
        await child.write({"type": "shutdown", "id": uuid4().hex, "token": child.token})


async def verify_handoff(child: ZaloChild, *, exited_cleanly: bool) -> None:
    """Judge a `drained` close once its process is gone, while the claim is still held: it is free of charge only if
    the process exited by itself with status 0 and no dispatched send is left unanswered. Anything else is the crash
    it amounts to, settled once by `interrupted`, which a disconnect or relink that landed first turns into a no-op."""
    if child.retirement.closed == "drained" and (not exited_cleanly or await has_unsettled(child.connection)):
        await interrupted(child.connection, "transport_failed")
