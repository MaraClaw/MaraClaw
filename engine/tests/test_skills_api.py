import uuid
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from tests.rate_limit_fakes import NOW, FakeRedis, install_limiter_redis

from app.api import skills as skills_api
from app.core import rate_limit
from app.core.security import get_current_user
from app.main import app
from app.records.skill import SkillRecord
from app.services.clawhub_search_throttle import SEARCHES_PER_WINDOW, WINDOW_SECONDS


@pytest.fixture
def org_admin_user():
    return SimpleNamespace(
        id=uuid.uuid4(),
        role="org_admin",
        tenant_id=uuid.uuid4(),
        is_active=True,
        department_id=None,
    )


@pytest.fixture
def platform_admin_user():
    return SimpleNamespace(
        id=uuid.uuid4(),
        role="platform_admin",
        tenant_id=uuid.uuid4(),
        is_active=True,
        department_id=None,
    )


@pytest.fixture
def client():
    transport = httpx.ASGITransport(app=app)

    async def _build():
        return httpx.AsyncClient(transport=transport, base_url="http://test")

    return _build


@pytest.mark.asyncio
async def test_org_admin_can_delete_custom_skill_via_browse(monkeypatch, client, org_admin_user):
    skill = SkillRecord(
        id=uuid.uuid4(),
        name="Tenant Skill",
        folder_name="tenant-skill",
        tenant_id=org_admin_user.tenant_id,
        is_builtin=False,
        files=[],
    )
    deleted: list[uuid.UUID] = []

    async def fake_get(*args, **kwargs):
        return skill

    async def fake_delete(skill_id):
        deleted.append(skill_id)

    monkeypatch.setattr(skills_api.skill_dao, "get_by_folder_for_tenant_scope", fake_get)
    monkeypatch.setattr(skills_api.skill_dao, "delete_with_files", fake_delete)
    app.dependency_overrides[get_current_user] = lambda: org_admin_user

    async with await client() as ac:
        response = await ac.delete("/api/skills/browse/delete", params={"path": "tenant-skill"})

    app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert deleted == [skill.id]


@pytest.mark.asyncio
async def test_org_admin_can_delete_custom_skill_directly(monkeypatch, client, org_admin_user):
    skill = SkillRecord(
        id=uuid.uuid4(),
        name="Tenant Skill",
        folder_name="tenant-skill",
        tenant_id=org_admin_user.tenant_id,
        is_builtin=False,
    )
    deleted: list[uuid.UUID] = []

    async def fake_get(*args, **kwargs):
        return skill

    async def fake_delete(skill_id):
        deleted.append(skill_id)

    monkeypatch.setattr(skills_api.skill_dao, "get_for_tenant_scope", fake_get)
    monkeypatch.setattr(skills_api.skill_dao, "delete_with_files", fake_delete)
    app.dependency_overrides[get_current_user] = lambda: org_admin_user

    async with await client() as ac:
        response = await ac.delete(f"/api/skills/{skill.id}")

    app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert deleted == [skill.id]


@pytest.mark.asyncio
async def test_browse_write_creates_tenant_skill_without_iterating_lazy_files(monkeypatch, client, platform_admin_user):
    created: dict[str, Any] = {}

    async def fake_get(*args, **kwargs):
        return None

    async def fake_create(*, obj_in):
        rec = SkillRecord(
            id=uuid.uuid4(),
            name=obj_in["name"],
            folder_name=obj_in["folder_name"],
            tenant_id=obj_in.get("tenant_id"),
            description=obj_in.get("description") or "",
            category=obj_in.get("category") or "custom",
            icon=obj_in.get("icon") or "--",
            is_builtin=False,
            files=[],
        )
        created["skill"] = rec
        return rec

    async def fake_file_create(*, obj_in):
        created["file"] = obj_in
        return SimpleNamespace(**obj_in, id=uuid.uuid4())

    monkeypatch.setattr(skills_api.skill_dao, "get_by_folder_for_tenant_scope", fake_get)
    monkeypatch.setattr(skills_api.skill_dao, "create", fake_create)
    monkeypatch.setattr(skills_api.skill_file_dao, "create", fake_file_create)
    app.dependency_overrides[get_current_user] = lambda: platform_admin_user

    async with await client() as ac:
        response = await ac.put(
            "/api/skills/browse/write",
            json={"path": "tenant-skill/SKILL.md", "content": "# test"},
        )

    app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert created["skill"].folder_name == "tenant-skill"
    assert created["skill"].tenant_id == platform_admin_user.tenant_id
    assert created["file"]["path"] == "SKILL.md"
    assert created["file"]["content"] == "# test"


class ClawhubSearchSpy:
    def __init__(self) -> None:
        self.key_lookups = 0
        self.params: list[dict[str, str]] = []


@pytest.fixture
def clawhub_search(monkeypatch: pytest.MonkeyPatch) -> tuple[FakeRedis, ClawhubSearchSpy]:
    redis = install_limiter_redis(monkeypatch)
    spy = ClawhubSearchSpy()

    async def get_key(_tenant_id: str | None) -> str:
        spy.key_lookups += 1
        return "clawhub-key"

    async def fetch(_endpoint: object, *, api_key: str, params: dict[str, str]):
        assert api_key == "clawhub-key"
        spy.params.append(params)
        return {"results": [{"slug": "research", "displayName": "Research"}]}, "https://clawhub.test"

    monkeypatch.setattr(skills_api, "_get_clawhub_key", get_key)
    monkeypatch.setattr(skills_api, "_fetch_clawhub_json", fetch)
    return redis, spy


def _signed_in(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    user = SimpleNamespace(id=uuid.uuid4(), role="member", tenant_id=uuid.uuid4(), is_active=True)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: user)
    return user


async def _search(client, q: str):
    async with await client() as ac:
        return await ac.get("/api/skills/clawhub/search", params={"q": q})


async def test_clawhub_search_forwards_the_trimmed_query_and_projects_the_results(
    monkeypatch: pytest.MonkeyPatch, client, clawhub_search: tuple[FakeRedis, ClawhubSearchSpy]
) -> None:
    _, spy = clawhub_search
    _signed_in(monkeypatch)

    response = await _search(client, "  research  ")

    assert response.status_code == 200
    assert spy.params == [{"q": "research"}]
    assert response.json() == [
        {
            "slug": "research",
            "displayName": "Research",
            "summary": None,
            "score": None,
            "version": None,
            "updatedAt": None,
        }
    ]


@pytest.mark.parametrize("q", ["ab", "x" * 100, "  ab  "])
async def test_clawhub_search_accepts_the_length_limits(
    monkeypatch: pytest.MonkeyPatch, client, clawhub_search: tuple[FakeRedis, ClawhubSearchSpy], q: str
) -> None:
    _signed_in(monkeypatch)

    response = await _search(client, q)

    assert response.status_code == 200


@pytest.mark.parametrize("q", ["", " ", "a", "  a  ", "x" * 101])
async def test_clawhub_search_rejects_a_query_outside_the_length_limits_before_any_work(
    monkeypatch: pytest.MonkeyPatch, client, clawhub_search: tuple[FakeRedis, ClawhubSearchSpy], q: str
) -> None:
    redis, spy = clawhub_search
    _signed_in(monkeypatch)

    response = await _search(client, q)

    assert response.status_code == 422
    assert redis.counts == {}
    assert spy.key_lookups == 0
    assert spy.params == []


async def test_clawhub_search_without_a_query_is_unprocessable(
    monkeypatch: pytest.MonkeyPatch, client, clawhub_search: tuple[FakeRedis, ClawhubSearchSpy]
) -> None:
    _signed_in(monkeypatch)

    async with await client() as ac:
        response = await ac.get("/api/skills/clawhub/search")

    assert response.status_code == 422


async def test_clawhub_search_answers_429_with_retry_after_once_the_users_budget_is_spent(
    monkeypatch: pytest.MonkeyPatch, client, clawhub_search: tuple[FakeRedis, ClawhubSearchSpy]
) -> None:
    redis, spy = clawhub_search
    user = _signed_in(monkeypatch)

    statuses = [(await _search(client, "research")).status_code for _ in range(SEARCHES_PER_WINDOW)]
    refused = await _search(client, "research")

    assert statuses == [200] * SEARCHES_PER_WINDOW
    assert refused.status_code == 429
    assert refused.headers["Retry-After"] == str(WINDOW_SECONDS)
    assert refused.json() == {"detail": rate_limit.TOO_MANY_REQUESTS_DETAIL}
    assert len(spy.params) == spy.key_lookups == SEARCHES_PER_WINDOW
    assert list(redis.counts) == [f"clawhub:search:user:{user.id}:{int(NOW.timestamp()) // WINDOW_SECONDS}"]


async def test_clawhub_search_budgets_are_per_user(
    monkeypatch: pytest.MonkeyPatch, client, clawhub_search: tuple[FakeRedis, ClawhubSearchSpy]
) -> None:
    first = _signed_in(monkeypatch)
    for _ in range(SEARCHES_PER_WINDOW + 1):
        _ = await _search(client, "research")
    second = SimpleNamespace(id=uuid.uuid4(), role="member", tenant_id=first.tenant_id, is_active=True)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: second)

    assert (await _search(client, "research")).status_code == 200


async def test_clawhub_search_fails_open_and_counts_it_under_its_scope_when_redis_is_down(
    monkeypatch: pytest.MonkeyPatch, client, clawhub_search: tuple[FakeRedis, ClawhubSearchSpy]
) -> None:
    redis, spy = clawhub_search
    redis.broken_on_execute = True
    _signed_in(monkeypatch)

    def fail_open_count() -> float:
        [family] = rate_limit.metric_families()
        return {dict(sample.labels)["scope"]: sample.value for sample in family.samples}["clawhub:search:user"]

    before = fail_open_count()
    response = await _search(client, "research")

    assert response.status_code == 200
    assert spy.params == [{"q": "research"}]
    assert fail_open_count() - before == 1
