import asyncio
import builtins
import importlib
import sys
import uuid
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from tests.skill_http_fakes import skill_pools

from app.core.json_types import JsonObject
from app.services import skill_provider
from app.services.agent_tools import ToolParameters


def _target():
    return importlib.import_module("app.services.agent_tool_exec.clawhub")


def _skills():
    return importlib.import_module("app.api.skills")


def _patch_tenant(monkeypatch: pytest.MonkeyPatch, tenant_id: str = "tenant-clawhub") -> None:
    async def get_tenant_id(_agent_id: uuid.UUID) -> str:
        return tenant_id

    monkeypatch.setattr("app.services.agent_tools._get_agent_tenant_id", get_tenant_id)


@pytest.mark.parametrize(
    ("name", "arguments", "expected"),
    [
        ("search", {"query": "  "}, "Missing required argument 'query'"),
        (
            "install",
            {"source": "  "},
            "❌ Missing required argument 'source'. Provide a ClawHub slug (e.g. 'market-research') or a GitHub URL.",
        ),
    ],
)
async def test_required_input_returns_before_api_import(
    monkeypatch: pytest.MonkeyPatch, name: str, arguments: ToolParameters, expected: str, tmp_path: Path
) -> None:
    target = _target()
    original_import = builtins.__import__

    def guarded_import(module_name: str, *args, **kwargs):
        if module_name == "app.api.skills":
            raise AssertionError("API helpers must not import before required input validation")
        return original_import(module_name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", guarded_import)

    result = (
        await target._search_clawhub(uuid.uuid4(), arguments)
        if name == "search"
        else await target._install_skill(uuid.uuid4(), tmp_path, arguments)
    )

    assert result == expected


@pytest.mark.parametrize("read", ["_get_clawhub_key", "_get_github_token"])
async def test_a_company_key_pasted_with_spaces_around_it_is_read_without_them(
    monkeypatch: pytest.MonkeyPatch, read: str
) -> None:
    # An HTTP client refuses such a header, and the answer of the search and of the install quotes its error.
    connection = AsyncMock()
    connection.fetchone.return_value = {"value": {"token": " k\ney \n"}}
    monkeypatch.setattr(_skills(), "connection_ctx", lambda: nullcontext(connection))

    assert await getattr(_skills(), read)(str(uuid.uuid4())) == "key"


async def test_search_formats_results_and_preserves_request_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    target = _target()
    skills = _skills()
    _patch_tenant(monkeypatch)
    endpoint = object()
    calls: list[tuple[object, str, JsonObject]] = []

    async def get_key(tenant_id: str) -> str:
        assert tenant_id == "tenant-clawhub"
        return "clawhub-key"

    async def fetch(search_endpoint: object, *, api_key: str, params: JsonObject) -> tuple[JsonObject, str]:
        calls.append((search_endpoint, api_key, params))
        return {
            "results": [
                {"displayName": "Research", "slug": "research", "summary": "a" * 121, "updatedAt": 1704110400000},
                {"slug": "brief"},
            ]
        }, "https://clawhub.test"

    monkeypatch.setattr(skills, "_clawhub_search_endpoint", endpoint)
    monkeypatch.setattr(skills, "_get_clawhub_key", get_key)
    monkeypatch.setattr(skills, "_fetch_clawhub_json", fetch)

    result = await target._search_clawhub(uuid.uuid4(), {"query": "  market research  "})

    assert calls == [(endpoint, "clawhub-key", {"q": "market research"})]
    assert result == (
        "Found 2 skill(s) matching 'market research':\n\n"
        "• **Research** (`research`) | Updated: 2024-01-01\n"
        f"  {'a' * 120}\n"
        "• **brief** (`brief`)\n\n"
        'To install a skill, use: install_skill(source="<slug>")'
    )


async def test_search_ignores_malformed_summary_and_updated_at(monkeypatch: pytest.MonkeyPatch) -> None:
    target = _target()
    skills = _skills()
    _patch_tenant(monkeypatch)

    async def get_key(_tenant_id: str) -> str:
        return "key"

    async def fetch(*_args, **_kwargs) -> tuple[JsonObject, str]:
        return {
            "results": [
                {"displayName": "Malformed", "slug": "malformed", "summary": 20, "updatedAt": "not-a-timestamp"}
            ]
        }, "https://clawhub.test"

    monkeypatch.setattr(skills, "_get_clawhub_key", get_key)
    monkeypatch.setattr(skills, "_fetch_clawhub_json", fetch)

    result = await target._search_clawhub(uuid.uuid4(), {"query": "topic"})

    assert "Malformed" in result
    assert "`malformed`" in result
    assert "20" not in result
    assert "not-a-timestamp" not in result


async def test_search_truncates_provider_error(monkeypatch: pytest.MonkeyPatch) -> None:
    target = _target()
    skills = _skills()
    _patch_tenant(monkeypatch)

    async def get_key(_tenant_id: str) -> str:
        return "key"

    async def fetch(*_args: object, **_kwargs: object) -> tuple[JsonObject, str]:
        raise RuntimeError("x" * 240)

    monkeypatch.setattr(skills, "_get_clawhub_key", get_key)
    monkeypatch.setattr(skills, "_fetch_clawhub_json", fetch)

    assert await target._search_clawhub(uuid.uuid4(), {"query": "topic"}) == f"❌ ClawHub search error: {'x' * 200}"


async def test_search_reports_no_matching_skills(monkeypatch: pytest.MonkeyPatch) -> None:
    target = _target()
    skills = _skills()
    _patch_tenant(monkeypatch)

    async def get_key(_tenant_id: str) -> str:
        return "key"

    async def fetch(*_args: object, **_kwargs: object) -> tuple[JsonObject, str]:
        return {"results": []}, "https://clawhub.test"

    monkeypatch.setattr(skills, "_get_clawhub_key", get_key)
    monkeypatch.setattr(skills, "_fetch_clawhub_json", fetch)

    assert await target._search_clawhub(uuid.uuid4(), {"query": "missing"}) == "No skills found matching 'missing'."


class _UpstreamResponse:
    def __init__(self, payload: JsonObject) -> None:
        self._payload = payload
        self.status_code = 200
        self.headers = {"content-type": "application/json"}

    def json(self) -> JsonObject:
        return self._payload


async def _search_through_the_real_fetch(
    monkeypatch: pytest.MonkeyPatch, answer: Callable[[], Awaitable[_UpstreamResponse]]
):
    skills = _skills()
    _patch_tenant(monkeypatch)

    async def get_key(_tenant_id: str) -> str:
        return "key"

    async def respond(_request: httpx.Request) -> httpx.Response:
        upstream = await answer()
        return httpx.Response(upstream.status_code, json=upstream.json(), headers=upstream.headers)

    monkeypatch.setattr(skills, "_get_clawhub_key", get_key)
    async with skill_pools(httpx.MockTransport(respond)):
        return await _target()._search_clawhub(uuid.uuid4(), {"query": "topic"})


async def test_search_lists_at_most_the_capped_number_of_results_from_the_shared_fetch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    total = skill_provider.MAX_CLAWHUB_RESULTS + 5

    async def answer() -> _UpstreamResponse:
        return _UpstreamResponse({"results": [{"slug": f"skill-{index}"} for index in range(total)]})

    result = await _search_through_the_real_fetch(monkeypatch, answer)

    assert result.startswith(f"Found {skill_provider.MAX_CLAWHUB_RESULTS} skill(s) matching 'topic':")
    assert f"(`skill-{skill_provider.MAX_CLAWHUB_RESULTS - 1}`)" in result
    assert f"(`skill-{skill_provider.MAX_CLAWHUB_RESULTS}`)" not in result


async def test_search_reports_a_stalled_upstream_when_the_shared_deadline_expires(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(skill_provider, "CLAWHUB_DEADLINE_SECONDS", 0.0)

    async def stall() -> _UpstreamResponse:
        await asyncio.Event().wait()
        raise AssertionError("the deadline must end the wait")

    result = await _search_through_the_real_fetch(monkeypatch, stall)

    assert result == "❌ ClawHub search error: 504: ClawHub did not answer in time. Please try again."


@pytest.mark.parametrize("source", ["../../ws-escape", ".", "..", "nested/skill", r"nested\skill"])
async def test_install_rejects_slug_that_is_not_a_safe_folder_component(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, source: str
) -> None:
    target = _target()
    skills = _skills()
    _patch_tenant(monkeypatch)

    async def get_key(_tenant_id: str) -> str:
        return "key"

    async def metadata(*_args: object, **_kwargs: object) -> tuple[JsonObject, str]:
        return {}, "https://clawhub.test"

    async def archive(*_args: object, **_kwargs: object) -> tuple[list[JsonObject], str]:
        return [{"path": "SKILL.md", "content": "must not write"}], "https://clawhub.test"

    monkeypatch.setattr(skills, "_get_clawhub_key", get_key)
    monkeypatch.setattr(skills, "_fetch_clawhub_skill_meta", metadata)
    monkeypatch.setattr(skills, "_fetch_clawhub_skill_archive", archive)

    result = await target._install_skill(uuid.uuid4(), tmp_path, {"source": source})

    assert result == "❌ Invalid skill folder name."
    assert not (tmp_path.parent / "ws-escape").exists()
    assert not (tmp_path / "skills").exists()


@pytest.mark.parametrize(
    ("metadata_error", "archive_files", "expected"),
    [
        ("x" * 240, None, f"Failed to connect to ClawHub: {'x' * 200}"),
        (None, [], "❌ No files found for skill 'empty-skill' in the ClawHub archive."),
    ],
)
async def test_install_reports_provider_and_no_file_errors(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    metadata_error: str | None,
    archive_files: list[JsonObject] | None,
    expected: str,
) -> None:
    target = _target()
    skills = _skills()
    _patch_tenant(monkeypatch)

    async def get_key(_tenant_id: str) -> str:
        return "key"

    async def metadata(*_args: object, **_kwargs: object) -> tuple[JsonObject, str]:
        if metadata_error is not None:
            raise RuntimeError(metadata_error)
        return {}, "https://clawhub.test"

    async def archive(*_args: object, **_kwargs: object) -> tuple[list[JsonObject], str]:
        assert archive_files is not None
        return archive_files, "https://clawhub.test"

    monkeypatch.setattr(skills, "_get_clawhub_key", get_key)
    monkeypatch.setattr(skills, "_fetch_clawhub_skill_meta", metadata)
    monkeypatch.setattr(skills, "_fetch_clawhub_skill_archive", archive)

    assert await target._install_skill(uuid.uuid4(), tmp_path, {"source": "empty-skill"}) == expected


async def test_facades_preserve_workspace_and_arguments_identity(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    agent_tools = importlib.import_module("app.services.agent_tools")
    clawhub = _target()
    agent_id = uuid.uuid4()
    search_arguments: ToolParameters = {"query": "same object"}
    install_arguments: ToolParameters = {"source": "same object"}
    received: list[tuple[object, ...]] = []

    async def search(observed_agent_id: uuid.UUID, arguments: ToolParameters) -> str:
        received.append(("search", observed_agent_id, arguments))
        return "searched"

    async def install(observed_agent_id: uuid.UUID, workspace: Path, arguments: ToolParameters) -> str:
        received.append(("install", observed_agent_id, workspace, arguments))
        return "installed"

    monkeypatch.setattr(clawhub, "_search_clawhub", search)
    monkeypatch.setattr(clawhub, "_install_skill", install)

    assert await agent_tools._search_clawhub(agent_id, search_arguments) == "searched"
    assert await agent_tools._install_skill(agent_id, tmp_path, install_arguments) == "installed"
    assert received == [("search", agent_id, search_arguments), ("install", agent_id, tmp_path, install_arguments)]
    assert received[0][2] is search_arguments
    assert received[1][3] is install_arguments


def test_owner_uses_agent_tools_tenant_lookup() -> None:
    from app.services import agent_tools
    from app.services.agent_tool_exec import clawhub

    assert clawhub.agent_tools is agent_tools


async def test_dispatcher_routes_literal_clawhub_name_and_direct_rejects_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    agent_tools = importlib.import_module("app.services.agent_tools")
    agent_id = uuid.uuid4()
    arguments: ToolParameters = {"query": "route"}
    received: list[tuple[object, ...]] = []

    async def tenant(_agent_id: uuid.UUID) -> str:
        return "tenant"

    async def search(observed_agent_id: uuid.UUID, observed_arguments: ToolParameters) -> str:
        received.append((observed_agent_id, observed_arguments))
        return "routed"

    async def log_activity(*_args, **_kwargs) -> None:
        return None

    monkeypatch.setattr(agent_tools, "_get_agent_tenant_id", tenant)
    monkeypatch.setattr(agent_tools, "_agent_workspace_root", lambda _agent_id: tmp_path)
    monkeypatch.setattr(agent_tools, "_search_clawhub", search)
    monkeypatch.setitem(sys.modules, "app.services.activity_logger", SimpleNamespace(log_activity=log_activity))

    assert await agent_tools.execute_tool("search_clawhub", arguments, agent_id, uuid.uuid4()) == "routed"
    assert received == [(agent_id, arguments)]
    assert received[0][1] is arguments
    assert await agent_tools._execute_tool_direct("search_clawhub", {}, agent_id) == (
        "Tool search_clawhub does not support post-approval execution"
    )
