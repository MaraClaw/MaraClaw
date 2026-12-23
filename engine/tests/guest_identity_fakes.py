from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

from pywhales.exceptions import NoSuchContainer

from app.services.guest_identity import GUEST_STOP_TIMEOUT_SECONDS, GuestIdentity, GuestSnapshot

RUNNING = SimpleNamespace(status="running", running=True, restarting=False)


def owned_guest(state: Any = RUNNING) -> GuestSnapshot:
    """What `resolve_guest` answers for the guest `owned`; `None` is a guest whose inspect had no state."""
    return GuestSnapshot(GuestIdentity("owned", "owned", None, ()), state, None, None, None, None)


@dataclass(slots=True)
class Guest:
    id: str
    name: str
    owner: str | None
    published_port: str | None = None
    status: str = "running"


class Containers:
    def __init__(self, *guests: Guest) -> None:
        self.guests = {guest.id: guest for guest in guests}
        self.calls: list[tuple[str, str]] = []
        self.threads: list[int] = []
        self.inspected: list[str] = []

    def inspect(self, reference: str) -> SimpleNamespace:
        import threading

        self.threads.append(threading.get_ident())
        self.inspected.append(reference)
        for guest in self.guests.values():
            if reference in (guest.id, guest.name):
                labels = {"maraclaw.agent_id": guest.owner} if guest.owner is not None else {}
                return SimpleNamespace(
                    id=guest.id,
                    name=guest.name,
                    config=SimpleNamespace(labels=labels),
                    host_config=SimpleNamespace(
                        port_bindings={"18789/tcp": [SimpleNamespace(host_port=guest.published_port)]}
                    ),
                    state=SimpleNamespace(status=guest.status, running=guest.status == "running", restarting=False),
                    mounts=[SimpleNamespace(destination="/home/node/custom-state")],
                    image="sha256:guest",
                )
        raise NoSuchContainer(["docker", "inspect", reference], 1)

    def stop(self, reference: str, *, time: int) -> None:
        import threading

        assert time == GUEST_STOP_TIMEOUT_SECONDS
        self.threads.append(threading.get_ident())
        self.calls.append(("stop", reference))

    def remove(self, references: list[str]) -> None:
        import threading

        self.threads.append(threading.get_ident())
        for reference in references:
            self.calls.append(("remove", reference))
            container = self.inspect(reference)
            del self.guests[container.id]

    def execute(self, reference: str, command: list[str], *, stream: bool = False) -> str:
        self.calls.append(("execute", reference))
        return ""


class Docker:
    def __init__(self, *guests: Guest) -> None:
        self.container = Containers(*guests)
