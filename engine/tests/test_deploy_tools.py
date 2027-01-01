import importlib
import json
import threading
import uuid
from collections.abc import Callable
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.services import agent_tools
from app.services.agent_tool_exec import (
    _agent_tool_exec_deploy as deploy_mod,
    _agent_tool_exec_deploy_ops as deploy_ops_mod,
)
from app.services.agent_tools import (
    _check_neon_quota_limit,
    _get_vercel_quota_summary,
    _get_vercel_token,
    _neon_create_database,
    _vercel_deploy,
    _vercel_get_deploy_logs,
    _vercel_list_deployments,
    _vercel_manage_domain,
    _vercel_set_env,
)
from guest_config_fakes import act_before_open
from im_token_cache_fakes import captured_app_log


@pytest.mark.asyncio
@patch("app.services.agent_tools._get_tool_config")
async def test_get_vercel_token(mock_get_config):
    # Case 1: Direct configuration present
    mock_get_config.return_value = {"vercel_token": "my-direct-token"}
    token = await _get_vercel_token(uuid.uuid4(), "vercel_list_deployments")
    assert token == "my-direct-token"

    # Case 2: Config is missing, fallback to vercel_deploy tool configuration
    mock_get_config.side_effect = lambda agent_id, tool_name: (
        None if tool_name == "vercel_list_deployments" else {"vercel_token": "fallback-token"}
    )
    token = await _get_vercel_token(uuid.uuid4(), "vercel_list_deployments")
    assert token == "fallback-token"


@pytest.mark.asyncio
@patch("httpx.AsyncClient.get")
async def test_check_neon_quota_limit(mock_get):
    # Case 1: Quota reached (1 project)
    mock_get.return_value = MagicMock(
        status_code=200, json=lambda: {"projects": [{"id": "proj_1", "name": "my-existing-db"}]}
    )
    is_blocked, msg = await _check_neon_quota_limit("test-key")
    assert is_blocked is True
    assert "Neon Free Tier Limit Reached" in msg

    # Case 2: Quota not reached (0 projects)
    mock_get.return_value = MagicMock(status_code=200, json=lambda: {"projects": []})
    is_blocked, msg = await _check_neon_quota_limit("test-key")
    assert is_blocked is False
    assert "0/1" in msg


@pytest.mark.asyncio
@patch("app.services.agent_tools._get_vercel_token")
@patch("httpx.AsyncClient.patch")
@patch("httpx.AsyncClient.post")
@patch("httpx.AsyncClient.get")
async def test_vercel_deploy_github(mock_get, mock_post, mock_patch, mock_get_token, tmp_path):
    mock_get_token.return_value = "fake-token"

    # Mock project protection patch
    mock_patch.return_value = MagicMock(status_code=200, json=dict)

    # Mock project linking and trigger
    mock_post.side_effect = [
        MagicMock(status_code=200, json=dict),  # Link repo
        MagicMock(status_code=200, json=lambda: {"id": "dep_123", "url": "test.vercel.app"}),  # Trigger deployment
    ]

    # Mock polling status to return READY immediately
    mock_get.side_effect = [
        MagicMock(status_code=200, json=lambda: {"id": "proj_123", "name": "my-project"}),  # Project check GET
        MagicMock(
            status_code=200, json=lambda: {"readyState": "READY", "url": "test.vercel.app"}
        ),  # Deployment info GET
        MagicMock(status_code=200, json=lambda: {"projects": []}),  # Project list for quota
        MagicMock(
            status_code=200, json=lambda: {"user": {"username": "test_user", "billing": {"plan": "Hobby"}}}
        ),  # User billing
    ]

    result = await _vercel_deploy(
        agent_id=uuid.uuid4(),
        ws=tmp_path,
        arguments={
            "project_name": "my-project",
            "deploy_method": "github",
            "github_repo": "owner/repo",
            "production": True,
        },
    )
    assert "Deployment triggered successfully" in result
    assert "test.vercel.app" in result


@pytest.mark.asyncio
async def test_deploy_polling_uses_facade_asyncio_without_live_sleep(monkeypatch, tmp_path):
    async def fake_sleep(delay: float) -> None:
        sleep_delays.append(delay)

    sleep_delays: list[float] = []
    monkeypatch.setattr(agent_tools, "_get_vercel_token", AsyncMock(return_value="fake-token"))
    monkeypatch.setattr(deploy_mod.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(httpx.AsyncClient, "patch", AsyncMock(return_value=MagicMock(status_code=200)))
    monkeypatch.setattr(
        httpx.AsyncClient,
        "post",
        AsyncMock(
            side_effect=[
                MagicMock(status_code=200, json=dict),
                MagicMock(status_code=200, json=lambda: {"id": "dep_123", "url": "test.vercel.app"}),
            ]
        ),
    )
    monkeypatch.setattr(
        httpx.AsyncClient,
        "get",
        AsyncMock(
            side_effect=[
                MagicMock(status_code=200, json=lambda: {"id": "proj_123"}),
                MagicMock(status_code=200, json=lambda: {"readyState": "QUEUED", "url": "test.vercel.app"}),
                MagicMock(status_code=200, json=lambda: {"readyState": "READY", "url": "test.vercel.app"}),
                MagicMock(status_code=200, json=lambda: {"projects": []}),
                MagicMock(
                    status_code=200, json=lambda: {"user": {"username": "test_user", "billing": {"plan": "Hobby"}}}
                ),
            ]
        ),
    )

    result = await _vercel_deploy(
        agent_id=uuid.uuid4(),
        ws=tmp_path,
        arguments={"project_name": "my-project", "deploy_method": "github", "github_repo": "owner/repo"},
    )

    assert sleep_delays == [2.0]
    assert result.startswith("✅")


@pytest.mark.asyncio
@patch("app.services.agent_tools._get_vercel_token")
async def test_vercel_deploy_missing_token_with_existing_source_dir(mock_get_token, tmp_path):
    mock_get_token.return_value = None
    source_dir = tmp_path / "site"
    source_dir.mkdir()

    result = await _vercel_deploy(
        agent_id=uuid.uuid4(),
        ws=tmp_path,
        arguments={"project_name": "my-project", "source_dir": "site"},
    )

    assert result == "❌ Vercel Access Token is not configured. Please paste your token in the tool settings."


@pytest.fixture
def deployed(monkeypatch: pytest.MonkeyPatch) -> dict[str, bytes]:
    """The files the last deployment was made of, by their path in it."""
    bodies: dict[str, bytes] = {}
    files: dict[str, bytes] = {}

    def vercel(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v2/files":
            bodies[request.headers["x-vercel-digest"]] = request.content
        elif request.method == "POST":
            files.update({file["file"]: bodies[file["sha"]] for file in json.loads(request.content)["files"]})
        return httpx.Response(200, json={"id": "dep_123", "readyState": "READY", "url": "site.vercel.app"})

    monkeypatch.setattr(agent_tools, "_get_vercel_token", AsyncMock(return_value="fake-token"))
    monkeypatch.setattr(agent_tools, "_get_vercel_quota_summary", AsyncMock(return_value=""))
    monkeypatch.setattr(
        deploy_mod, "_httpx_client", lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(vercel))
    )
    return files


@pytest.fixture
def agent_folder(tmp_path: Path) -> Path:
    """An agent with a project in its workspace, beside another agent the guest planted links to."""
    agent = tmp_path / "agent"
    for path in ("agent/workspace/site/css/a.css", "agent/openclaw.json", "agent/credentials/key", "other/soul.md"):
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        _ = (tmp_path / path).write_text(path)
    (agent / "workspace/up").symlink_to("../../other", target_is_directory=True)
    (agent / "workspace/site/up").symlink_to("../../../other", target_is_directory=True)
    (agent / "workspace/site/leak.md").symlink_to("../../../other/soul.md")
    return agent


@pytest.mark.parametrize("source_dir", ["workspace/site", "/workspace/site/", "workspace/./site"])
async def test_vercel_deploy_uploads_the_project_and_follows_no_link_in_it(
    deployed: dict[str, bytes], agent_folder: Path, source_dir: str
):
    result = await _vercel_deploy(uuid.uuid4(), agent_folder, {"project_name": "site", "source_dir": source_dir})

    assert result.startswith("✅")
    assert "- **Left out** (a link, or not readable): leak.md\n" in result
    assert "Not taken by Vercel" not in result
    assert deployed == {"css/a.css": b"agent/workspace/site/css/a.css"}


def _answer_as_vercel(monkeypatch: pytest.MonkeyPatch, vercel: Callable[[httpx.Request], httpx.Response]) -> None:
    monkeypatch.setattr(agent_tools, "_get_vercel_token", AsyncMock(return_value="fake-token"))
    monkeypatch.setattr(agent_tools, "_get_vercel_quota_summary", AsyncMock(return_value=""))
    monkeypatch.setattr(
        deploy_mod, "_httpx_client", lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(vercel))
    )


@pytest.mark.parametrize(
    ("created", "state", "start"),
    [(200, "READY", "✅"), (200, "ERROR", "⚠️"), (400, "", "❌ Failed to trigger upload deployment: missing_files\n")],
    ids=["ready", "failed-build", "refused-deployment"],
)
async def test_vercel_deploy_names_the_files_vercel_did_not_take_and_still_lists_them(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, created: int, state: str, start: str
):
    # Given a project of which Vercel refuses two files, each with another status.
    answers = {"index.html": 200, "big.js": 413, "css/a.css": 503}
    (tmp_path / "workspace/site/css").mkdir(parents=True)
    for name in answers:
        _ = (tmp_path / "workspace/site" / name).write_text(name)
    listed: list[str] = []

    def vercel(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v2/files":
            return httpx.Response(answers[request.content.decode()])
        if request.url.path == "/v13/deployments":
            listed.extend(file["file"] for file in json.loads(request.content)["files"])
            return (
                httpx.Response(200, json={"id": "dep_123"})
                if created == 200
                else httpx.Response(created, text="missing_files")
            )
        return httpx.Response(200, json={"readyState": state, "url": "site.vercel.app"})

    _answer_as_vercel(monkeypatch, vercel)

    # When it is deployed.
    result = await _vercel_deploy(uuid.uuid4(), tmp_path, {"project_name": "site", "source_dir": "workspace/site"})

    # Then the answer names both files and statuses, whatever became of the deployment that lists all three.
    assert result.startswith(start)
    assert "- **Not taken by Vercel** (HTTP 413, 503): big.js, css/a.css\n" in result
    assert sorted(listed) == sorted(answers)


async def test_vercel_deploy_names_at_most_twenty_files_vercel_did_not_take(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    (tmp_path / "workspace/site").mkdir(parents=True)
    for number in range(22):
        _ = (tmp_path / f"workspace/site/{number}.css").write_text("body {}")
    _answer_as_vercel(
        monkeypatch,
        lambda request: httpx.Response(
            500 if request.url.path == "/v2/files" else 200, json={"id": "dep_123", "readyState": "READY"}
        ),
    )

    result = await _vercel_deploy(uuid.uuid4(), tmp_path, {"project_name": "site", "source_dir": "workspace/site"})

    (line,) = [line for line in result.splitlines() if line.startswith("- **Not taken by Vercel** (HTTP 500): ")]
    assert line.count(".css") == 20
    assert line.endswith(" and 2 more")


@pytest.mark.parametrize("swapped", ["site", "css"])
async def test_vercel_deploy_names_no_file_of_a_folder_swapped_for_a_link_while_it_is_read(
    deployed: dict[str, bytes], agent_folder: Path, monkeypatch: pytest.MonkeyPatch, swapped: str
):
    folder = agent_folder / "workspace/site" if swapped == "site" else agent_folder / "workspace/site/css"

    def swap() -> None:
        _ = folder.rename(agent_folder / "moved")
        folder.symlink_to(agent_folder.parent / "other", target_is_directory=True)

    act_before_open(monkeypatch, swapped, swap)

    result = await _vercel_deploy(uuid.uuid4(), agent_folder, {"project_name": "site", "source_dir": "workspace/site"})

    assert folder.is_symlink()
    assert "soul.md" not in result
    assert deployed == {}


@pytest.mark.parametrize(
    "source_dir",
    ["..", "../other", "/../other", "workspace/../../other", "workspace/up", ".", "", "workspace/..", "credentials"],
)
async def test_vercel_deploy_publishes_no_folder_outside_the_agents_own_files(
    deployed: dict[str, bytes], agent_folder: Path, source_dir: str
):
    result = await _vercel_deploy(uuid.uuid4(), agent_folder, {"project_name": "site", "source_dir": source_dir})

    assert result.startswith("❌")
    assert deployed == {}


@pytest.mark.parametrize(
    "source_dir",
    [
        "enterprise_info",
        "/enterprise_info/",
        "enterprise_info/brand",
        "Enterprise_Info",
        "workspace/../enterprise_info",
        "workspace/brand",
    ],
)
async def test_vercel_deploy_publishes_no_company_information(
    deployed: dict[str, bytes], agent_folder: Path, source_dir: str
):
    # Given company information in the agent's folder, and a link to it that the guest planted
    (agent_folder / "enterprise_info/brand").mkdir(parents=True)
    _ = (agent_folder / "enterprise_info/brand/profile.json").write_text("for the company only")
    (agent_folder / "workspace/brand").symlink_to("../enterprise_info/brand", target_is_directory=True)
    # A disk that ignores letter case has this folder already.
    (agent_folder / "Enterprise_Info").mkdir(exist_ok=True)

    result = await _vercel_deploy(uuid.uuid4(), agent_folder, {"project_name": "site", "source_dir": source_dir})

    assert result == (
        f"❌ '{source_dir}' is shared company information, which cannot be published. "
        "Name the project's folder, e.g. 'workspace/my-app'."
    )
    assert deployed == {}


async def test_vercel_deploy_publishes_nothing_when_a_file_is_too_large(
    deployed: dict[str, bytes], agent_folder: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(deploy_mod, "MAX_DEPLOY_FILE_BYTES", 40)
    _ = (agent_folder / "workspace/site/big.bin").write_bytes(b"x" * 41)

    result = await _vercel_deploy(uuid.uuid4(), agent_folder, {"project_name": "site", "source_dir": "workspace/site"})

    assert result.startswith("❌ 'big.bin' is larger than")
    assert deployed == {}


async def test_vercel_deploy_reads_the_project_off_the_event_loop(
    deployed: dict[str, bytes], agent_folder: Path, monkeypatch: pytest.MonkeyPatch
):
    read, threads = deploy_mod.open_regular_file, []

    def noted(root: Path, relative: str):
        threads.append(threading.current_thread())
        return read(root, relative)

    monkeypatch.setattr(deploy_mod, "open_regular_file", noted)

    _ = await _vercel_deploy(uuid.uuid4(), agent_folder, {"project_name": "site", "source_dir": "workspace/site"})

    assert list(deployed) == ["css/a.css"]
    assert threads
    assert threading.current_thread() not in threads


@pytest.mark.parametrize("method", ["github", "upload"])
async def test_vercel_deploy_logs_ids_and_statuses_and_no_name_path_or_reply(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, method: str
):
    # Given a project whose name, files and provider replies all carry the marker.
    agent_id, site = uuid.uuid4(), tmp_path / "workspace/marker-42"
    (site / "css").mkdir(parents=True)
    _ = (site / "css/marker-42.css").write_text("body {}")
    (site / "marker-42.md").symlink_to(tmp_path / "secret")
    refused = httpx.Response(500, text="marker-42 refused")

    def vercel(request: httpx.Request) -> httpx.Response:
        if request.method == "PATCH":
            return httpx.Response(403, text="marker-42 denied") if method == "github" else httpx.Response(200)
        if request.url.path in ("/v9/projects/marker-42/link", "/v2/files"):
            return refused
        return httpx.Response(200, json={"id": "dep_123", "readyState": "READY", "url": "marker-42.vercel.app"})

    monkeypatch.setattr(agent_tools, "_get_vercel_token", AsyncMock(return_value="fake-token"))
    monkeypatch.setattr(agent_tools, "_get_vercel_quota_summary", AsyncMock(return_value=""))
    monkeypatch.setattr(
        deploy_mod, "_httpx_client", lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(vercel))
    )

    # When it is deployed.
    with captured_app_log() as log:
        result = await _vercel_deploy(
            agent_id,
            tmp_path,
            {
                "project_name": "marker-42",
                "source_dir": "workspace/marker-42",
                "deploy_method": method,
                "github_repo": "owner/marker-42",
            },
        )

    # Then each line names the agent and the status or the error's type, and the answer keeps the names.
    facts = {
        "github": ["exists", "HTTP 403", "HTTP 500"],
        "upload": ["exists", "disabled", "StorageLinkRefusedError", "HTTP 500"],
    }[method]
    assert "marker-42" not in "".join(log)
    assert [fact for line, fact in zip(log, facts, strict=True) if fact not in line or str(agent_id) not in line] == []
    assert result.startswith("✅")
    assert "- **URL**: https://marker-42.vercel.app\n" in result
    assert "- **Project Name**: marker-42\n" in result
    assert ("- **Left out** (a link, or not readable): marker-42.md\n" in result) is (method == "upload")


@pytest.mark.asyncio
@patch("app.services.agent_tools._get_vercel_token")
@patch("httpx.AsyncClient.get")
async def test_vercel_list_deployments_formats_integer_millisecond_timestamp(mock_get, mock_get_token):
    mock_get_token.return_value = "fake-token"
    mock_get.return_value = MagicMock(
        status_code=200,
        json=lambda: {
            "deployments": [
                {
                    "url": "my-project-git-main.vercel.app",
                    "state": "READY",
                    "created": 1700000000000,
                    "uid": "dep_123",
                }
            ]
        },
    )

    result = await _vercel_list_deployments(
        agent_id=uuid.uuid4(),
        arguments={"project_name": "my-project"},
    )

    assert "📋 **Deployments for my-project**:" in result
    assert "Created: 2023-11-14 22:13:20 UTC" in result
    assert "ID: `dep_123`" in result


@pytest.mark.asyncio
@patch("app.services.agent_tools._get_vercel_token")
@patch("httpx.AsyncClient.get")
async def test_vercel_get_deploy_logs_strips_url_prefixed_deployment_id(mock_get, mock_get_token):
    mock_get_token.return_value = "fake-token"
    mock_get.return_value = MagicMock(
        status_code=200,
        json=lambda: [
            {"payload": {"text": "  build started  "}},
            {"text": "build finished"},
        ],
    )

    result = await _vercel_get_deploy_logs(
        agent_id=uuid.uuid4(),
        arguments={"deployment_id": "https://my-project.vercel.app/some/path"},
    )

    mock_get.assert_awaited_once()
    assert mock_get.await_args.args[0] == "https://api.vercel.com/v2/deployments/my-project.vercel.app/events"
    assert "Logs for deployment my-project.vercel.app" in result
    assert "build started" in result
    assert "build finished" in result


@pytest.mark.asyncio
@patch("app.services.agent_tools._get_vercel_token")
@patch("httpx.AsyncClient.post")
async def test_vercel_set_env(mock_post, mock_get_token):
    mock_get_token.return_value = "fake-token"
    mock_post.return_value = MagicMock(status_code=201, json=dict)

    result = await _vercel_set_env(
        agent_id=uuid.uuid4(),
        arguments={"project_name": "my-project", "key": "DATABASE_URL", "value": "postgres://..."},
    )
    assert "set successfully" in result


@pytest.mark.asyncio
@patch("app.services.agent_tools._get_vercel_token")
async def test_vercel_set_env_missing_token_preserves_message(mock_get_token):
    mock_get_token.return_value = None

    result = await _vercel_set_env(
        agent_id=uuid.uuid4(),
        arguments={
            "project_name": "my-project",
            "key": "DATABASE_URL",
            "value": "postgres://...",
        },
    )

    assert result == "❌ Vercel Access Token is not configured."


@pytest.mark.asyncio
@patch("app.services.agent_tools._get_vercel_token")
@patch("httpx.AsyncClient.post")
@patch("httpx.AsyncClient.get")
@patch("httpx.AsyncClient.patch")
async def test_vercel_set_env_conflict_updates(mock_patch, mock_get, mock_post, mock_get_token):
    mock_get_token.return_value = "fake-token"

    # Mock conflict 403 ENV_ALREADY_EXISTS
    mock_post.return_value = MagicMock(status_code=403, text='{"error":{"code":"ENV_ALREADY_EXISTS"}}')
    # Mock list envs to retrieve ID
    mock_get.return_value = MagicMock(
        status_code=200, json=lambda: {"envs": [{"id": "env_abc", "key": "DATABASE_URL"}]}
    )
    # Mock patch request
    mock_patch.return_value = MagicMock(status_code=200, json=dict)

    result = await _vercel_set_env(
        agent_id=uuid.uuid4(),
        arguments={"project_name": "my-project", "key": "DATABASE_URL", "value": "postgres://new-value"},
    )
    assert "updated successfully" in result


@pytest.mark.asyncio
@patch("app.services.agent_tools._get_vercel_token")
@patch("httpx.AsyncClient.get")
async def test_vercel_manage_domain_check(mock_get, mock_get_token):
    mock_get_token.return_value = "fake-token"

    mock_get.return_value = MagicMock(status_code=200, json=lambda: {"available": True, "price": 10, "period": 1})

    result = await _vercel_manage_domain(agent_id=uuid.uuid4(), arguments={"action": "check", "domain": "example.com"})
    assert "example.com" in result
    assert "Available for purchase: Yes" in result
    assert "$10" in result


@pytest.mark.asyncio
@patch("app.services.agent_tools._get_tool_config")
@patch("app.services.agent_tools._check_neon_quota_limit")
@patch("httpx.AsyncClient.get")
@patch("httpx.AsyncClient.post")
async def test_neon_create_database_auto_resolve_org_id(mock_post, mock_get, mock_quota, mock_get_config):
    mock_get_config.return_value = {"neon_api_key": "fake-key"}
    mock_quota.return_value = (False, "")

    # Mock GET for organizations (returns single org)
    mock_get.return_value = MagicMock(
        status_code=200, json=lambda: {"organizations": [{"id": "org-resolved-123", "name": "Test Org"}]}
    )

    # Mock POST for project creation
    mock_post.return_value = MagicMock(
        status_code=201,
        json=lambda: {"project": {"id": "proj_123"}, "connection_uri": "postgresql://user:pass@host/neondb"},
    )

    result = await _neon_create_database(agent_id=uuid.uuid4(), arguments={"project_name": "my-neon-project"})
    assert "database created successfully" in result
    assert "postgresql://user:pass@host/neondb" in result
    assert "proj_123" in result


@pytest.mark.asyncio
@patch("app.services.agent_tools._get_tool_config")
@patch("app.services.agent_tools._check_neon_quota_limit")
@patch("httpx.AsyncClient.post")
async def test_neon_create_database_with_provided_org_id(mock_post, mock_quota, mock_get_config):
    mock_get_config.return_value = {"neon_api_key": "fake-key"}
    mock_quota.return_value = (False, "")

    mock_post.return_value = MagicMock(
        status_code=201,
        json=lambda: {"project": {"id": "proj_123"}, "connection_uri": "postgresql://user:pass@host/neondb"},
    )

    result = await _neon_create_database(
        agent_id=uuid.uuid4(), arguments={"project_name": "my-neon-project", "org_id": "my-manual-org"}
    )
    assert "database created successfully" in result


@pytest.mark.asyncio
@patch("app.services.agent_tools._get_tool_config")
@patch("app.services.agent_tools._check_neon_quota_limit")
async def test_neon_create_database_quota_blocked_passthrough(mock_quota, mock_get_config):
    quota_message = "quota blocked exactly"
    mock_get_config.return_value = {"neon_api_key": "fake-key"}
    mock_quota.return_value = (True, quota_message)

    result = await _neon_create_database(
        agent_id=uuid.uuid4(),
        arguments={"project_name": "my-neon-project"},
    )

    assert result == quota_message


@pytest.mark.asyncio
@patch("httpx.AsyncClient.get")
async def test_get_vercel_quota_summary_returns_fallback_when_httpx_raises(mock_get):
    mock_get.side_effect = RuntimeError("network disabled")

    result = await _get_vercel_quota_summary("fake-token")

    assert result == "📊 **Vercel Account status**: Active (Quota details unavailable)"


DEPLOY_AGENT = uuid.uuid4()


@pytest.mark.parametrize(
    ("call", "facts", "answer"),
    [
        (
            lambda: _vercel_manage_domain(DEPLOY_AGENT, {"action": "check", "domain": "marker-42.example"}),
            [[DEPLOY_AGENT, "HTTP 404"], [DEPLOY_AGENT, "HTTP 502"]],
            "🌐 **Domain Check: marker-42.example**\n- Available for purchase: No\n- Price: $0",
        ),
        (
            lambda: _get_vercel_quota_summary("fake-token"),
            [["ConnectError"]],
            "📊 **Vercel Account status**: Active (Quota details unavailable)",
        ),
        (
            lambda: _check_neon_quota_limit("fake-key"),
            [["ConnectError"]],
            (False, "📊 **Neon Account Quota**: Normal (unable to retrieve detailed quota)"),
        ),
        (
            lambda: _neon_create_database(DEPLOY_AGENT, {"project_name": "marker-42"}),
            [["ConnectError"], [DEPLOY_AGENT, "ConnectError"]],
            "❌ Failed to create Neon project: marker-42 exists",
        ),
    ],
    ids=["domain-check", "vercel-quota", "neon-quota", "neon-organization"],
)
async def test_deploy_helpers_log_ids_and_statuses_and_no_provider_text(monkeypatch, call, facts, answer):
    # Given providers whose replies and errors carry the marker.
    def provider(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/availability"):
            return httpx.Response(404, text="marker-42 unknown")
        if request.url.path.endswith("/price"):
            return httpx.Response(502, text="marker-42 unavailable")
        if request.method == "POST":
            return httpx.Response(409, text="marker-42 exists")
        raise httpx.ConnectError("marker-42 is unreachable", request=request)

    monkeypatch.setattr(agent_tools, "_get_vercel_token", AsyncMock(return_value="fake-token"))
    monkeypatch.setattr(agent_tools, "_get_tool_config", AsyncMock(return_value={"neon_api_key": "fake-key"}))
    monkeypatch.setattr(
        deploy_ops_mod, "_httpx_client", lambda **_: httpx.AsyncClient(transport=httpx.MockTransport(provider))
    )

    # When the helper runs.
    with captured_app_log() as log:
        result = await call()

    # Then the log holds the status or the error's type, and the answer is unchanged.
    assert "marker-42" not in "".join(log)
    assert [fact for line, expected in zip(log, facts, strict=True) for fact in expected if str(fact) not in line] == []
    assert result == answer


@pytest.mark.asyncio
async def test_extracted_deploy_facade_wrappers_delegate_to_modules(monkeypatch, tmp_path):
    deploy = importlib.import_module("app.services.agent_tool_exec._agent_tool_exec_deploy")
    deploy_ops = importlib.import_module("app.services.agent_tool_exec._agent_tool_exec_deploy_ops")
    agent_id = uuid.uuid4()

    async def extracted_deploy(observed_agent_id, observed_ws, arguments):
        return f"deploy:{observed_agent_id}:{observed_ws}:{arguments['project_name']}"

    async def extracted_env(observed_agent_id, arguments):
        return f"env:{observed_agent_id}:{arguments['project_name']}"

    async def extracted_neon(observed_agent_id, arguments):
        return f"neon:{observed_agent_id}:{arguments['project_name']}"

    monkeypatch.setattr(deploy, "_vercel_deploy", extracted_deploy)
    monkeypatch.setattr(deploy_ops, "_vercel_set_env", extracted_env)
    monkeypatch.setattr(deploy_ops, "_neon_create_database", extracted_neon)

    deployed = await _vercel_deploy(agent_id, tmp_path, {"project_name": "app"})
    env = await _vercel_set_env(agent_id, {"project_name": "app"})
    neon = await _neon_create_database(agent_id, {"project_name": "db"})

    assert deployed == f"deploy:{agent_id}:{tmp_path}:app"
    assert env == f"env:{agent_id}:app"
    assert neon == f"neon:{agent_id}:db"
