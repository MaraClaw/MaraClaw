"""The guest I/O lane as tests see it: its metric label, the places it holds, a way to fill every one and a stand-in
that records and refuses the calls one module makes to it."""

from collections.abc import Callable, Collection
from functools import partial
from types import ModuleType

import pytest

from app.core.thread_lanes import ThreadLane
from app.core.thread_slots import SlotsBusyError
from app.services.guest_io import GUEST_IO_LANE, WAITERS_PER_THREAD
from guest_config_fakes import Saturation, saturate

GUEST_LANE = "guest-io-lane"
GUEST_PLACES = GUEST_IO_LANE.size * (1 + WAITERS_PER_THREAD)


def fill_guest_lane() -> Saturation:
    """Every thread and waiting place of the guest lane taken by callers that stay parked until `release`."""
    return saturate(GUEST_IO_LANE, GUEST_PLACES)


class BusyFiles:
    """Stand-in for `module.GUEST_IO_LANE` as one module sees it, like `docker_lane_fakes.BusyLane` for Docker.

    Every admitted call is recorded by the name of its function and still runs on the real lane; like a full queue, a
    scripted refusal raises `SlotsBusyError` before the call runs. With `only`, a function outside it fails the test.
    """

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        module: ModuleType,
        *,
        only: Collection[Callable[..., object]] | None = None,
    ) -> None:
        self.admitted: list[str] = []
        self.refused: list[str] = []
        self.refusing: Callable[[str], bool] = lambda _name: False
        real = module.GUEST_IO_LANE
        assert isinstance(real, ThreadLane)
        files = self

        class Lane:
            async def run[T](self, work: Callable[[], T], *, abandon_on_cancel: bool = False) -> T:
                function = work.func if isinstance(work, partial) else work
                name = getattr(function, "__name__", repr(function))
                assert only is None or function in only, f"{name} reached the guest lane"
                if files.refusing(name):
                    files.refused.append(name)
                    raise SlotsBusyError
                files.admitted.append(name)
                return await real.run(work, abandon_on_cancel=abandon_on_cancel)

        monkeypatch.setattr(module, "GUEST_IO_LANE", Lane())

    def refuse_first(self, count: int, *names: str) -> None:
        """Refuse the next `count` calls to the named functions (to any function when none is named)."""
        left = count

        def refusing(name: str) -> bool:
            nonlocal left
            if left == 0 or (names and name not in names):
                return False
            left -= 1
            return True

        self.refusing = refusing

    def lift(self) -> None:
        self.refusing = lambda _name: False
