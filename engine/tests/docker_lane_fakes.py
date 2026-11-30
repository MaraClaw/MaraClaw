"""Stand-in for ``run_docker`` as one module sees it: calls are recorded and a refusal is scripted."""

from collections.abc import Callable
from types import ModuleType

import pytest

from app.services.docker_capacity import DockerBusyError, DockerPriority


class BusyLane:
    """Every admitted call of ``module.run_docker`` is recorded and still runs on the real lane; like a full queue, a
    refusal raises ``DockerBusyError`` before the call runs."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, module: ModuleType) -> None:
        self.admitted: list[tuple[str, DockerPriority | None]] = []
        self.refused: list[str] = []
        self.refusing: Callable[[str], bool] = lambda _name: False
        real = module.run_docker

        async def run_docker(
            function: Callable[..., object], *args: object, priority: DockerPriority | None = None, **options: bool
        ) -> object:
            name = getattr(function, "__name__", repr(function))
            if self.refusing(name):
                self.refused.append(name)
                raise DockerBusyError
            self.admitted.append((name, priority))
            return await real(function, *args, priority=priority, **options)

        monkeypatch.setattr(module, "run_docker", run_docker)

    def refuse_first(self, count: int, *names: str) -> None:
        """Refuse the next ``count`` calls to the named operations (to any operation when none is named)."""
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
