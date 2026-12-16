"""Mounted receipt downloads while a real PostgreSQL writer wins the storage window."""

from datetime import datetime
from typing import Literal
from uuid import uuid4

import pytest
from anyio import Event, create_task_group, fail_after
from httpx import AsyncClient, Response

from app.config import get_settings
from app.dao.user_dao import user_dao
from app.db.pool import close_pool, get_pool, init_pool, ping_pool
from app.db.session import connection_ctx
from app.records.organization_billing import VIETNAM
from app.services.organization_billing_worker import run_billing_pass
from organization_admission_fixtures import PNG_BYTES, OrganizationScenario, organization_scenario
from test_organization_billing_http_postgres import PAYER, REVIEW, api, at, enroll, page, receipt, refused

__all__ = ["api", "organization_scenario"]


@pytest.mark.parametrize(
    "change", ["none", "deactivate", "reactivate", "reviewer", "filename", "storage_key", "sha256", "size_bytes"]
)
async def test_receipt_download_releases_checkout_and_fences_publication(
    organization_scenario: OrganizationScenario,
    api: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    change: Literal["none", "deactivate", "reactivate", "reviewer", "filename", "storage_key", "sha256", "size_bytes"],
) -> None:
    s = organization_scenario
    # Each case logs in as the same fixture account; do not share a long Redis login budget across schemas.
    with monkeypatch.context() as login_settings:
        login_settings.setattr(get_settings(), "AUTH_RATE_LIMIT_WINDOW_SECONDS", 1)
        payer = await enroll(s, api, monkeypatch, 2031)
    due = datetime(2031, 2, 28, 0, 15, tzinfo=VIETNAM)
    at(monkeypatch, due)
    await run_billing_pass(now=due)
    (invoice,) = page(await api.get(PAYER, headers=payer.headers)).items
    attempt = uuid4()
    suffix = f"/{invoice.id}/attempts/{attempt}/evidence"
    (await api.post(PAYER + suffix, headers=payer.headers, files=receipt())).raise_for_status()
    url, headers = (
        (f"{REVIEW}/{payer.tenant}{suffix}", s.headers(s.genesis))
        if change == "reviewer"
        else (PAYER + suffix, payer.headers)
    )
    receipt_changed = change in ("filename", "storage_key", "sha256", "size_bytes")
    if receipt_changed:
        # Only in this test's disposable schema: model a receipt repaired out of band.
        await s.db.execute("ALTER TABLE organization_billing_attempts DISABLE TRIGGER billing_attempt_write_once")
    if change == "none":
        conninfo = get_pool().conninfo
        assert isinstance(conninfo, str)
        await close_pool()
        await init_pool(conninfo=conninfo, min_size=1, max_size=1)

    object_read, release = Event(), Event()
    read_bytes = s.storage.read_bytes_bounded

    async def pause_after_read(key: str, max_bytes: int) -> bytes:
        data = await read_bytes(key, max_bytes)
        object_read.set()
        await release.wait()
        return data

    monkeypatch.setattr(s.storage, "read_bytes_bounded", pause_after_read)
    response: Response | None = None

    async def download() -> None:
        nonlocal response
        response = await api.get(url, headers=headers)

    with fail_after(10):
        async with create_task_group() as tasks:
            tasks.start_soon(download)
            await object_read.wait()
            if change == "none":
                with fail_after(2):
                    assert await ping_pool(), "The only request checkout must be reusable during receipt I/O"
            else:
                async with connection_ctx() as db:
                    await db.execute("SET LOCAL lock_timeout = '2s'")
                    await db.execute("SET LOCAL statement_timeout = '4s'")
                    if receipt_changed:
                        changed = await db.fetchval(
                            """UPDATE organization_billing_attempts SET
                               filename = CASE WHEN %(change)s='filename' THEN 'renamed.png' ELSE filename END,
                               storage_key = CASE WHEN %(change)s='storage_key' THEN %(storage_key)s ELSE storage_key END,
                               sha256 = CASE WHEN %(change)s='sha256' THEN repeat('1',64) ELSE sha256 END,
                               size_bytes = CASE WHEN %(change)s='size_bytes' THEN size_bytes+1 ELSE size_bytes END
                               WHERE invoice_id=%(invoice)s AND id=%(id)s RETURNING id""",
                            {
                                "change": change,
                                "invoice": invoice.id,
                                "id": attempt,
                                "storage_key": f"_organization_renewals/{payer.tenant}/{invoice.id}/{attempt}/{uuid4()}.png",
                            },
                        )
                        assert changed == attempt
                    else:
                        actor = await user_dao.get(s.genesis.id if change == "reviewer" else payer.id)
                        assert actor is not None
                        assert actor.is_active
                        inactive = await user_dao.update(db_obj=actor, obj_in={"is_active": False})
                        if change == "reactivate":
                            active = await user_dao.update(db_obj=inactive, obj_in={"is_active": True})
                            assert active.is_active
            release.set()

    assert response is not None
    if change == "none":
        assert response.status_code == 200
        assert response.content == PNG_BYTES
        return

    assert PNG_BYTES not in response.content
    if change == "reactivate":
        assert response.status_code == 401
        assert (await api.get(url, headers=headers)).status_code == 401
    elif change == "deactivate":
        refused(response, 404, "not_found")
    elif change == "reviewer":
        refused(response, 403, "forbidden")
    else:
        refused(response, 503, "unavailable")
