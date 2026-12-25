"""PostgreSQL: a new SSO scan session removes a few long-expired ones."""

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import anyio
import pytest
from anyio import Path
from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient

import app.services.sso_scan_sessions as service
from app.api import sso
from app.db.errors import DbError
from app.db.session import bind_crud_connection
from company_admission_fixtures import AdmissionScenario, admission_scenario

__all__ = ["admission_scenario"]

_REFUSING_FUNCTION = (
    "CREATE FUNCTION refuse_scan_write() RETURNS trigger LANGUAGE plpgsql AS "
    "$$ BEGIN RAISE EXCEPTION 'scan session write refused'; END $$"
)


@pytest.fixture
async def client(admission_scenario: AdmissionScenario) -> AsyncIterator[AsyncClient]:
    """The SSO routes in the transaction setup of `app.main`, on the scenario's pool."""
    app = FastAPI()
    app.include_router(sso.router, prefix="/api", dependencies=[Depends(bind_crud_connection)])
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://sso.test") as http:
        yield http


async def seed(scenario: AdmissionScenario, *, expired: timedelta, status: str = "pending") -> UUID:
    """Store a session that ran out `expired` ago; a negative value is still live."""
    session_id = uuid4()
    await scenario.db.execute(
        "INSERT INTO sso_scan_sessions (id, status, expires_at) VALUES (%(id)s, %(status)s, %(expires_at)s)",
        {"id": session_id, "status": status, "expires_at": datetime.now(UTC) - expired},
    )
    return session_id


async def remaining(scenario: AdmissionScenario) -> set[object]:
    return {row["id"] for row in await scenario.db.fetchall("SELECT id FROM sso_scan_sessions")}


async def create(client: AsyncClient) -> UUID:
    response = await client.post("/api/sso/session")
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"session_id", "expires_at"}
    return UUID(body["session_id"])


async def test_each_new_session_removes_the_twenty_oldest_long_expired_ones(
    admission_scenario: AdmissionScenario, client: AsyncClient
) -> None:
    scenario = admission_scenario
    statuses = ("pending", "scanned", "authorized", "completed", "failed", "expired")
    # Stored newest first, so that the order in the table is the opposite of the order by age.
    old = [
        await seed(scenario, expired=timedelta(hours=2, minutes=minute), status=statuses[minute % len(statuses)])
        for minute in range(25)
    ]
    kept = {
        await seed(scenario, expired=timedelta(minutes=10)),
        await seed(scenario, expired=timedelta(minutes=-5)),
        await seed(scenario, expired=timedelta(minutes=-5), status="authorized"),
    }

    first = await create(client)
    assert await remaining(scenario) == {*old[:5], *kept, first}
    second = await create(client)
    assert await remaining(scenario) == {*kept, first, second}


async def test_a_session_that_just_ran_out_still_reads_as_expired(
    admission_scenario: AdmissionScenario, client: AsyncClient
) -> None:
    scenario = admission_scenario
    long_gone = await seed(scenario, expired=timedelta(hours=2))
    recent = await seed(scenario, expired=timedelta(minutes=10))

    _ = await create(client)
    response = await client.get(f"/api/sso/session/{recent}/status")

    assert long_gone not in await remaining(scenario)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "expired"


async def test_a_new_session_does_not_wait_for_a_row_another_session_holds(
    admission_scenario: AdmissionScenario, client: AsyncClient
) -> None:
    scenario = admission_scenario
    held = await seed(scenario, expired=timedelta(hours=3))
    for _ in range(3):
        _ = await seed(scenario, expired=timedelta(hours=2))

    with anyio.fail_after(10):
        async with scenario.db.raw.transaction():
            await scenario.db.execute("SELECT id FROM sso_scan_sessions WHERE id = %(id)s FOR UPDATE", {"id": held})
            created = await create(client)
            assert await remaining(scenario) == {held, created}


async def test_a_failed_purge_is_logged_and_keeps_the_new_session(
    admission_scenario: AdmissionScenario, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    scenario = admission_scenario
    old = {await seed(scenario, expired=timedelta(hours=2)) for _ in range(3)}
    await scenario.db.execute(_REFUSING_FUNCTION)
    await scenario.db.execute(
        "CREATE TRIGGER refuse_scan_delete BEFORE DELETE ON sso_scan_sessions "
        "FOR EACH ROW EXECUTE FUNCTION refuse_scan_write()"
    )
    failures: list[str] = []
    monkeypatch.setattr(service, "logger", SimpleNamespace(exception=failures.append))

    created = await create(client)

    assert await remaining(scenario) == {*old, created}
    assert len(failures) == 1


async def test_a_request_that_cannot_store_its_session_removes_nothing(
    admission_scenario: AdmissionScenario, client: AsyncClient
) -> None:
    scenario = admission_scenario
    old = {await seed(scenario, expired=timedelta(hours=2)) for _ in range(3)}
    await scenario.db.execute(_REFUSING_FUNCTION)
    await scenario.db.execute(
        "CREATE TRIGGER refuse_scan_insert BEFORE INSERT ON sso_scan_sessions "
        "FOR EACH ROW EXECUTE FUNCTION refuse_scan_write()"
    )

    with pytest.raises(DbError):
        _ = await client.post("/api/sso/session")

    assert await remaining(scenario) == old


async def test_the_baseline_creates_the_expiry_index_once(admission_scenario: AdmissionScenario) -> None:
    scenario = admission_scenario

    async def index() -> tuple[object, object, str]:
        row = await scenario.db.fetchone(
            "SELECT oid, relfilenode, pg_get_indexdef(oid) AS definition FROM pg_class "
            "WHERE oid = to_regclass('ix_sso_scan_sessions_expires_at')"
        )
        assert row is not None
        return row["oid"], row["relfilenode"], str(row["definition"])

    before = await index()
    assert before[2].endswith("USING btree (expires_at)")
    await scenario.db.execute(await Path("scripts/schema_baseline.sql").read_text())
    assert await index() == before
