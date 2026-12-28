"""No copy of a key is left after a whole transfer of an agent (opt-in ``BOOTSTRAP_TEST_DATABASE_URL``)."""

import json
import tempfile
from base64 import b64encode
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Final
from uuid import UUID, uuid4

import pytest

from app.api import background_tasks
from app.config import get_settings
from app.dao.llm_dao import llm_model_dao
from app.records.company_transfer import TransferChoice
from app.records.organization_plan import OrganizationPlanId
from app.services import (
    company_transfer_cleanup as service,
    company_transfer_credentials as credentials,
    workspace_mirror,
)
from app.services.agent_mcp_sync import desired_servers
from app.services.agent_runtime_loss import recovery_snapshot_id
from app.services.guest_secret_copies import MARKER
from app.services.openclaw_update_snapshot import snapshot_path
from app.services.storage_runtime import facade
from app.services.storage_runtime.quota_s3 import ManagedS3StorageBackend
from app.services.workspace_mirror import MirrorMode, ReconcileReport, reconcile_agent
from company_admission_fixtures import AdmissionScenario, admission_scenario
from guest_config_fakes import store_profiles
from host_disk_fakes import private_ledger
from s3_wire_server import S3Server
from secret_copy_fakes import files_with, hidden, make_key, rows
from test_company_transfer_cleanup_postgres import local_runtime, progress, reschedule
from test_company_transfer_copies_postgres import _fill as fill_records, _kept as kept_records
from test_company_transfer_postgres import transfer_scenario
from test_company_transfer_scrub_files import said, say
from test_company_transfer_tier_postgres import _approve as approve, _seed as seed_agent
from tier_limit_fixtures import set_tenant_tier

__all__ = ["admission_scenario", "local_runtime", "transfer_scenario"]

KEY: Final = make_key("uuid")  # of a model of the company
PASSWORD: Final = make_key("password")[:7]  # of its database, which only the config of the guest tells
LOGIN: Final = make_key("uuid", 1)  # which only a login in a database of OpenClaw tells
CHANGED_LAST: Final = "workspace/as-it-is.md"


def files(key: str, password: str, login: str) -> dict[str, bytes]:
    return {**files_with(key, password), "workspace/login.md": f"It was {login}.\n".encode()}


def ways(secret: str) -> list[bytes]:
    """A secret as it is, its halves, and the part of it that is the same in the base64 of any text around it."""
    text = secret.encode()
    encoded = [b64encode(b" " * before + text)[4 if before else 0 : -4] for before in range(3)]
    return [text, *(half.encode() for half in rows(secret, len(secret) // 2)), *encoded]


@dataclass(frozen=True)
class Moving:
    """An agent of a company with a bucket, whose files and records have copies of three secrets."""

    scenario: AdmissionScenario
    root: Path
    bucket: S3Server
    store: ManagedS3StorageBackend
    agent_id: UUID

    @property
    def folder(self) -> Path:
        return self.root / str(self.agent_id)

    async def mirror(self) -> ReconcileReport:
        return await reconcile_agent(self.agent_id, self.folder, self.store, mode=MirrorMode.FULL, budget_seconds=60)

    async def copies(self) -> list[str]:
        """Where a copy of one of the secrets is, looked for without the code that takes them out."""
        kept = {
            **{str(path): path.read_bytes() for path in self.root.rglob("*") if path.is_file()},
            **self.bucket.state.objects,
            **{place: str(row).encode() for place, row in (await kept_records(self.scenario, self.agent_id)).items()},
            "definitions": json.dumps(await desired_servers(self.agent_id)).encode(),
        }
        found = [*ways(KEY), *ways(LOGIN), PASSWORD.encode()]
        return [place for place, data in kept.items() if any(way in data for way in found)]


@pytest.fixture
async def moving(
    transfer_scenario: AdmissionScenario, local_runtime: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Moving]:
    scenario, bucket = transfer_scenario, S3Server()
    bucket.start()
    store = ManagedS3StorageBackend(
        bucket="bucket", endpoint_url=bucket.endpoint, access_key_id="key", secret_access_key="secret"
    )
    monkeypatch.setattr(facade, "_storage_backend", store)
    monkeypatch.setattr(get_settings(), "PROCESS_ROLE", "all")
    monkeypatch.setattr(tempfile, "tempdir", str(local_runtime))
    monkeypatch.setenv("STORAGE_LOCAL_ROOT", str(private_ledger(monkeypatch)))  # for the child, which sees no patch
    clock = workspace_mirror._wall_clock_ns
    monkeypatch.setattr(workspace_mirror, "_wall_clock_ns", lambda: clock() + 600 * 10**9)  # every file has settled
    # The company has a key and a server with a password.
    await set_tenant_tier(scenario.db, scenario.target_id, OrganizationPlanId.PRO)
    model = {
        "provider": "openai",
        "model": "m",
        "label": "M",
        "api_key_encrypted": KEY,
        "tenant_id": scenario.source_id,
    }
    _ = await llm_model_dao.create(obj_in=model)
    await scenario.db.execute(
        "INSERT INTO tools(id,name,display_name,description,type,category,icon,parameters_schema,config_schema,"
        "is_default,tenant_id,mcp_server_name) "
        "VALUES(%(id)s,'pool','Pool','','mcp','','','{}','{}',false,%(tenant)s,'pool')",
        {"id": uuid4(), "tenant": scenario.source_id},
    )
    # The agent has written both down, and a login of its own.
    moving = Moving(scenario, local_runtime, bucket, store, await seed_agent(scenario, "Moving"))
    for name, text in files(KEY, PASSWORD, LOGIN).items():
        path = moving.folder / name
        path.parent.mkdir(parents=True, exist_ok=True)
        _ = path.write_bytes(text)
    servers = {"pool": {"command": "pool", "env": {"DB_PASSWORD": PASSWORD}}}
    _ = (moving.folder / "openclaw.json").write_text(json.dumps({"mcp": {"servers": servers}}))
    store_profiles(moving.folder, "xai:default", access=LOGIN)
    say(moving.folder, f"use {KEY} or {LOGIN}", b64encode(KEY.encode()).decode())
    await fill_records(scenario, moving.agent_id, f"{KEY}\n{LOGIN}\nDB_PASSWORD={PASSWORD}\n")
    before = snapshot_path(moving.folder, recovery_snapshot_id(moving.agent_id)) / "workspace/notes.md"
    before.parent.mkdir(parents=True)
    _ = before.write_text(KEY)
    # All of it is in the bucket too, but for what it has written last.
    assert (await moving.mirror()).pushed >= len(files(KEY, PASSWORD, LOGIN))
    with (moving.folder / CHANGED_LAST).open("ab") as file:
        _ = file.write(b"And one more line.\n")
    assert len(await moving.copies()) > 15
    yield moving
    bucket.stop()


async def assert_nothing_is_left(moving: Moving) -> None:
    clean = files(hidden(KEY), hidden(PASSWORD), hidden(LOGIN))
    clean[CHANGED_LAST] += b"And one more line.\n"
    assert await moving.copies() == []
    assert {name: (moving.folder / name).read_bytes() for name in clean} == clean
    assert said(moving.folder) == [f"use {MARKER} or {MARKER}", b64encode(hidden(KEY).encode()).decode()]
    # And the mirror finds nothing to settle but what the agent has written last, which is still what counts.
    report = await moving.mirror()
    assert (report.conflicts, report.pulled) == (0, 0)
    assert {name: moving.bucket.state.objects[f"{moving.agent_id}/{name}"] for name in clean} == clean
    assert not (moving.folder / "workspace/conflicts").exists()


@pytest.mark.parametrize("choice", TransferChoice)
async def test_a_transferred_agent_has_no_copy_of_a_key_of_its_old_company(
    moving: Moving, choice: TransferChoice
) -> None:
    # When the transfer is approved.
    response = await approve(moving.scenario, choice)
    assert response.status_code == 200, response.text
    await background_tasks.drain_background_tasks(grace_seconds=60)
    # Then the agent is ready, and no copy is left of what it knew.
    assert await progress(moving.scenario, moving.agent_id) == ("completed", 1, None)
    await assert_nothing_is_left(moving)


@pytest.mark.parametrize("choice", TransferChoice)
async def test_an_attempt_after_one_that_failed_half_way_finds_the_same_copies(
    moving: Moving, monkeypatch: pytest.MonkeyPatch, choice: TransferChoice
) -> None:
    # Given an attempt that ends after the bucket and the files, and before the databases.
    def fail(*_arguments: object, **_options: object) -> None:
        raise OSError("the disk is full")

    with monkeypatch.context() as patch:
        patch.setattr(credentials._Databases, "clean", fail)
        assert (await approve(moving.scenario, choice)).status_code == 200
        await background_tasks.drain_background_tasks(grace_seconds=60)
    assert await progress(moving.scenario, moving.agent_id) == ("pending", 1, "OSError")
    assert LOGIN in said(moving.folder)[0]
    # When the next one is due.
    await reschedule(moving.scenario, moving.agent_id, -1)
    assert await service.reconcile_transfer_cleanup()
    # Then it leaves no copy either.
    assert await progress(moving.scenario, moving.agent_id) == ("completed", 2, None)
    await assert_nothing_is_left(moving)
