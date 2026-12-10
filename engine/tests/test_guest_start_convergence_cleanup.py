"""A guest that passed readiness loses the convergence copies OpenClaw left in its state directory; any other keeps them."""

from unittest.mock import AsyncMock

import pytest

from app.services import guest_start
from app.services.guest_admission import GuestStartPreflightError, GuestStartStoppedError
from test_guest_start_replay import env, ready_guest
from test_openclaw_convergence import CONFIG_COPY, plant, plant_copies

__all__ = ["env", "ready_guest"]

RECREATED_IMAGE = f"sha256:{'a' * 64}"


@pytest.mark.parametrize("path", ["adopted", "created", "recreated"])
async def test_a_start_that_passes_readiness_removes_the_convergence_copies(env, monkeypatch, path):
    # Given the copies of a first boot in the agent's state directory, and a start by each route to readiness.
    manager, docker, agent = env
    if path == "created":
        docker.guests.clear()
        agent.container_id = None
    if path == "recreated":
        docker.guests["old"].state.status = "exited"
        docker.guests["old"].image = RECREATED_IMAGE
        agent.status = "stopped"
        monkeypatch.setattr(guest_start, "layer_caused_block", AsyncMock(return_value=True))
        monkeypatch.setattr(guest_start, "remeasure_after_recreation", AsyncMock())
    copies = plant_copies(manager._agent_dir(agent.id))
    # When the guest passes readiness.
    await manager.start_container(agent)
    # Then the start published running and the copies are gone.
    assert agent.status == "running"
    assert (docker.removed == ["old"]) == (path == "recreated")
    assert [copy for copy in copies if copy.exists()] == []


@pytest.mark.parametrize("outcome", ["unready", "stopped"])
@pytest.mark.parametrize("existing", [True, False])
async def test_a_start_that_does_not_pass_readiness_keeps_the_convergence_copies(env, monkeypatch, outcome, existing):
    # Given the copies of a first boot, and a guest that is never ready or a start that is stopped while it waits.
    manager, docker, agent = env
    if not existing:
        docker.guests.clear()
        agent.container_id = None
    copies = plant_copies(manager._agent_dir(agent.id))

    async def not_ready(_client, _reference, *, halted=None):
        if outcome == "stopped":
            raise GuestStartStoppedError("cancelled")
        return False

    monkeypatch.setattr(guest_start, "guest_ready", not_ready)
    # When the start ends without readiness.
    with pytest.raises(GuestStartStoppedError if outcome == "stopped" else GuestStartPreflightError):
        await manager.start_container(agent)
    # Then every copy is still there.
    assert [copy for copy in copies if not copy.exists()] == []


async def test_a_cleanup_that_fails_does_not_fail_a_start_that_succeeded(env, tmp_path):
    # Given a guest that replaced its state directory by a link to a directory holding copies.
    manager, _docker, agent = env
    directory = manager._agent_dir(agent.id)
    elsewhere = tmp_path / "elsewhere"
    outside = plant_copies(elsewhere)
    (directory / "state").symlink_to(elsewhere / "state", target_is_directory=True)
    own = plant(directory, CONFIG_COPY)
    # When the guest passes readiness.
    result = await manager.start_container(agent)
    # Then the start still succeeded, the other patterns were still cleaned and nothing behind the link was touched.
    assert (result, agent.status) == ("old", "running")
    assert not own.exists()
    assert [copy for copy in outside if not copy.exists()] == []
