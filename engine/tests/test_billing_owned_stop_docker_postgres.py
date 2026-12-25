"""Opt-in stop proof for two labelled, isolated throwaway guests and real PostgreSQL.

Set ``BILLING_STOP_TEST_DOCKER_HOST`` to a local Docker socket (``unix://...``) and ``BILLING_STOP_TEST_RUN_ID`` to a new
UUID, beside the database variable of ``organization_scenario``.
"""

import os
from collections.abc import Callable, Generator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from uuid import UUID

import pytest
from pywhales import Container, DockerClient
from pywhales.exceptions import NoSuchContainer

from app.config import get_settings
from app.services import agent_billing_stops as stops, organization_billing_worker as worker
from app.services.guest_identity import AGENT_LABEL
from organization_admission_fixtures import OrganizationScenario, organization_scenario
from test_billing_enforcement_worker_postgres import pay
from test_organization_billing_checkpoint_postgres import add_agent
from test_organization_billing_settlement_postgres import DAY, enrolled

__all__ = ["organization_scenario"]

# The guests only need a shell. This is the image of scripts/pg-throwaway.sh, so it is already there and nothing is pulled.
_IMAGE = "postgres:18.6-alpine"
_QA_LABEL = "maraclaw.qa.billing-stop"


@contextmanager
def isolated_guests(client: DockerClient, run_id: UUID, agent: UUID) -> Generator[tuple[str, str]]:
    run_label = {_QA_LABEL: run_id.hex}
    base = f"billing-stop-{run_id.hex}"
    owned_name, foreign_name = f"{base}-owned", f"{base}-foreign"
    network = client.network.create(f"{base}-net", labels=run_label, internal=True)
    try:
        ids: list[str] = []
        for name, owner in ((owned_name, agent), (foreign_name, run_id)):
            guest = client.run(
                _IMAGE,
                ["-c", "exec sleep 600"],
                entrypoint="/bin/sh",
                name=name,
                networks=[network.id],
                labels={**run_label, AGENT_LABEL: str(owner)},
                detach=True,
                healthcheck=False,
                pull="never",
            )
            assert isinstance(guest, Container)
            ids.append(guest.id)
        yield ids[0], ids[1]
    finally:
        for name in (owned_name, foreign_name):
            try:
                guest = client.container.inspect(name)
                cfg = guest.config
            except NoSuchContainer:
                continue
            assert cfg is not None
            assert (cfg.labels or {}).get(_QA_LABEL) == run_id.hex
            client.container.remove(guest.id, force=True, volumes=True)
        client.network.remove(network.id)


async def test_paid_checkpoint_stops_only_owned_guest_and_observes_absence(
    organization_scenario: OrganizationScenario,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    record_property: Callable[[str, str], None],
) -> None:
    host = os.environ.get("BILLING_STOP_TEST_DOCKER_HOST")
    raw_run_id = os.environ.get("BILLING_STOP_TEST_RUN_ID")
    if host is None or raw_run_id is None:
        pytest.skip("BILLING_STOP_TEST_DOCKER_HOST and BILLING_STOP_TEST_RUN_ID are required for Docker stop QA")
    assert host.startswith("unix://")
    run_id = UUID(raw_run_id)
    client = DockerClient(host=host, default_timeout=45)
    s = organization_scenario
    payer = await enrolled(s, monkeypatch)
    owner, invoice = payer.key.tenant_id, payer.key.invoice_id
    first, absent = sorted([await add_agent(s.db, owner, payer.actor) for _ in range(2)])
    cutoff = payer.due + 7 * DAY
    monkeypatch.setattr(get_settings(), "STORAGE_LOCAL_ROOT", str(tmp_path))
    monkeypatch.setattr(get_settings(), "ORGANIZATION_BILLING_ENFORCEMENT_ENABLED", True)
    monkeypatch.setattr(stops.agent_manager, "docker_client", client)
    workspace = tmp_path / str(first) / "workspace"
    workspace.mkdir(parents=True)
    keep_file = workspace / "keep.txt"
    keep_file.write_text("retained", encoding="utf-8")
    await s.db.execute("UPDATE agents SET heartbeat_enabled=false, status='running' WHERE id=%(a)s", {"a": first})
    assert await worker.run_overdue_pass(now=cutoff) is None
    await pay(s, payer, cutoff)
    monkeypatch.setattr(get_settings(), "ORGANIZATION_BILLING_ENFORCEMENT_ENABLED", False)
    assert await s.db.fetchall("SELECT * FROM organization_billing_blocks") == []

    with isolated_guests(client, run_id, first) as (owned, foreign):
        record_property("docker_scope", f"run={run_id.hex}; owned={owned}; foreign={foreign}; image={_IMAGE}")
        # Even with a correctly labelled candidate, a foreign mandatory reference forbids any stop.
        await s.db.execute("UPDATE agents SET container_id=%(c)s WHERE id=%(a)s", {"a": first, "c": foreign})
        assert await stops.run_stop_page() == first
        for identifier in (owned, foreign):
            state = client.container.inspect(identifier).state
            assert state is not None
            assert state.running is True
        assert (
            await s.db.fetchval("SELECT stopped_at FROM agent_billing_suspensions WHERE agent_id=%(a)s", {"a": first})
            is None
        )
        assert await stops.run_stop_page(first) == absent
        assert await stops.run_stop_page(absent) is None

        # A nonterminal ambiguous state must not become a stop observation.
        await s.db.execute("UPDATE agents SET container_id=NULL WHERE id=%(a)s", {"a": first})
        client.container.pause(owned)
        assert await stops.run_stop_page() == first
        paused = client.container.inspect(owned).state
        assert paused is not None
        assert paused.paused is True
        assert (
            await s.db.fetchval("SELECT stopped_at FROM agent_billing_suspensions WHERE agent_id=%(a)s", {"a": first})
            is None
        )
        client.container.unpause(owned)

        # Label-only discovery must run a real stop and then inspect again.
        assert await stops.run_stop_page() == first
        state = client.container.inspect(owned).state
        assert state is not None
        assert state.status == "exited"
        assert state.running is False
        foreign_state = client.container.inspect(foreign).state
        assert foreign_state is not None
        assert foreign_state.running is True
        assert keep_file.read_text(encoding="utf-8") == "retained"
        assert await s.db.fetchone("SELECT heartbeat_enabled,status FROM agents WHERE id=%(a)s", {"a": first}) == {
            "heartbeat_enabled": False,
            "status": "stopped",
        }
        markers = await s.db.fetchall("SELECT agent_id,invoice_id,stopped_at FROM agent_billing_suspensions")
        assert {(r["agent_id"], r["invoice_id"]) for r in markers} == {(first, invoice), (absent, invoice)}
        assert all(isinstance(r["stopped_at"], datetime) for r in markers)
        assert await stops.run_stop_page() is None

    assert client.container.list(all=True, filters=[("label", f"{_QA_LABEL}={run_id.hex}")]) == []
    assert client.network.list(filters=[("label", f"{_QA_LABEL}={run_id.hex}")]) == []
