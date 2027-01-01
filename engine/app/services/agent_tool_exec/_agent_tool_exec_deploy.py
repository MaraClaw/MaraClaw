from __future__ import annotations

import asyncio
import hashlib
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

import anyio
from httpx import Response

from app.core.json_types import (
    JsonObject,
    is_any_list,
    is_str_dict,
    json_as_str,
    json_object_from_response,
    json_value_from_response,
    object_list_from_row,
)
from app.core.logging import logger
from app.services import agent_tools
from app.services.agent_tool_exec.registry import ToolArguments, ToolArgumentValue
from app.services.file_storage_paths import is_company_information, is_member_visible_path
from app.services.storage_runtime.base import StorageReadLimitExceededError
from app.services.storage_runtime.bounded import read_bounded
from app.services.storage_runtime.local_contained import open_regular_file, walk_contained

MAX_DEPLOY_FILE_BYTES = 100 * 1024 * 1024  # read whole into memory, one file at a time
_MAX_NAMED_FILES = 20
_IGNORED_DIRS = frozenset({".git", "node_modules", ".next", "dist", ".vercel", "out", "build"})


def _httpx_module():
    import httpx

    return httpx


def _httpx_client(*args: object, **kwargs: object):
    return _httpx_module().AsyncClient(*args, **kwargs)


def _response_mapping(response: Response) -> JsonObject:
    return json_object_from_response(response)


def _nested_mapping(value: object) -> Mapping[object, object]:
    return cast("Mapping[object, object]", value) if isinstance(value, dict) else {}


def _string_argument(arguments: ToolArguments, name: str, default: str = "") -> str:
    value = arguments.get(name)
    return value if isinstance(value, str) else default


def _project_files(agent_root: Path, source_dir: Path) -> list[Path]:
    """Every file of the project but those of its build output and dependencies; blocking."""
    found: list[Path] = []
    for folder, dirs, files in walk_contained(agent_root, source_dir.relative_to(agent_root).as_posix()):
        dirs[:] = [name for name in dirs if name not in _IGNORED_DIRS]
        found.extend(source_dir / folder / name for name in files)
    return found


def _named(paths: list[str]) -> str:
    more = f" and {len(paths) - _MAX_NAMED_FILES} more" if len(paths) > _MAX_NAMED_FILES else ""
    return ", ".join(paths[:_MAX_NAMED_FILES]) + more


def _not_taken(refused: dict[str, int]) -> str:
    """The reply's line about the files whose upload Vercel refused, by path and HTTP status; empty without one."""
    if not refused:
        return ""
    statuses = ", ".join(map(str, sorted(set(refused.values()))))
    return f"- **Not taken by Vercel** (HTTP {statuses}): {_named(list(refused))}\n"


def _read_project_file(agent_root: Path, path: Path) -> tuple[bytes, str]:
    """A file's bytes and SHA-1, read through no link the guest planted; blocking."""
    with open_regular_file(agent_root, path.relative_to(agent_root).as_posix()) as stream:
        data = read_bounded(stream, MAX_DEPLOY_FILE_BYTES)
    return data, hashlib.sha1(data, usedforsecurity=False).hexdigest()


async def _vercel_deploy(agent_id: uuid.UUID, ws: Path, arguments: ToolArguments) -> str:
    project_name = _string_argument(arguments, "project_name")
    source_dir_arg = _string_argument(arguments, "source_dir", ".")
    deploy_method = _string_argument(arguments, "deploy_method", "upload")
    github_repo = _string_argument(arguments, "github_repo")
    framework = _string_argument(arguments, "framework")
    production = arguments.get("production") is True

    if not project_name:
        return "❌ Missing required argument 'project_name'."

    token = await agent_tools._get_vercel_token(agent_id, "vercel_deploy")
    if token in (None, ""):
        return "❌ Vercel Access Token is not configured. Please paste your token in the tool settings."

    headers = {"Authorization": f"Bearer {token}"}
    agent_root = Path(await anyio.Path(ws).resolve())
    source_dir_path = Path(await anyio.Path(agent_root / source_dir_arg.lstrip("/")).resolve())
    if not source_dir_path.is_relative_to(agent_root):
        return "❌ Access denied: source directory is outside the workspace"
    if not await anyio.Path(source_dir_path).is_dir():
        return f"❌ Source directory '{source_dir_arg}' does not exist in workspace."
    # A deployment is public, and beside the workspace the agent's own folder holds its keys and settings and can hold
    # company information that an earlier release put there.
    if deploy_method != "github":
        project = source_dir_path.relative_to(agent_root).as_posix()
        if is_company_information(project):
            return f"❌ '{source_dir_arg}' is shared company information, which cannot be published. Name the project's folder, e.g. 'workspace/my-app'."
        if source_dir_path == agent_root or not is_member_visible_path(project):
            return f"❌ '{source_dir_arg}' holds the agent's own keys and settings. Name the project's folder, e.g. 'workspace/my-app'."

    async with _httpx_client(timeout=60.0) as client:
        try:
            project_res = await client.get(f"https://api.vercel.com/v9/projects/{project_name}", headers=headers)
            if project_res.status_code == 200:
                logger.info(f"[Vercel] Agent {agent_id} deploys to a project that exists")
            else:
                payload = {"name": project_name}
                if framework:
                    payload["framework"] = framework
                create_res = await client.post("https://api.vercel.com/v9/projects", headers=headers, json=payload)
                if create_res.status_code not in (200, 201):
                    return f"❌ Failed to create Vercel project '{project_name}': {create_res.text}"

            patch_payload = {"ssoProtection": None, "passwordProtection": None}
            patch_res = await client.patch(
                f"https://api.vercel.com/v9/projects/{project_name}", headers=headers, json=patch_payload
            )
            if patch_res.status_code == 200:
                logger.info(f"[Vercel] Successfully disabled deployment protection for agent {agent_id}")
            else:
                logger.warning(
                    f"[Vercel] Failed to disable deployment protection for agent {agent_id}: HTTP {patch_res.status_code}"
                )

            dep_id = None
            dep_url = None
            left_out: list[str] = []
            refused: dict[str, int] = {}
            if deploy_method == "github":
                if not github_repo:
                    return "❌ Argument 'github_repo' (format 'owner/repo') is required when deploy_method='github'."
                link_payload = {"type": "github", "repo": github_repo}
                link_res = await client.post(
                    f"https://api.vercel.com/v9/projects/{project_name}/link", headers=headers, json=link_payload
                )
                if link_res.status_code not in (200, 201, 409):
                    logger.warning(f"[Vercel] Repo linking for agent {agent_id} returned HTTP {link_res.status_code}")
                deploy_payload: dict[str, ToolArgumentValue] = {
                    "name": project_name,
                    "gitSource": {"type": "github", "repo": github_repo, "ref": "main"},
                }
                if production:
                    deploy_payload["target"] = "production"
                dep_res = await client.post(
                    "https://api.vercel.com/v13/deployments", headers=headers, json=deploy_payload
                )
                if dep_res.status_code not in (200, 201):
                    return f"❌ Failed to trigger GitHub deployment: {dep_res.text}"
                dep_data = _response_mapping(dep_res)
                dep_id = json_as_str(dep_data.get("id"))
                dep_url = json_as_str(dep_data.get("url"))
            else:
                files_payload: list[ToolArgumentValue] = []
                for file_path in await anyio.to_thread.run_sync(_project_files, agent_root, source_dir_path):
                    rel_path = file_path.relative_to(source_dir_path)
                    try:
                        file_bytes, sha1 = await anyio.to_thread.run_sync(_read_project_file, agent_root, file_path)
                    except StorageReadLimitExceededError as too_large:
                        limit = too_large.max_bytes // (1024 * 1024)
                        return f"❌ '{rel_path}' is larger than the {limit} MB a deployed file may have. Nothing was deployed."
                    except Exception as e:
                        logger.warning(
                            f"[Vercel] Could not read a project file of agent {agent_id}: {type(e).__name__}"
                        )
                        left_out.append(str(rel_path))
                        continue
                    file_size = len(file_bytes)
                    file_headers = {
                        **headers,
                        "Content-Type": "application/octet-stream",
                        "x-vercel-digest": sha1,
                        "x-vercel-size": str(file_size),
                    }
                    upload_res = await client.post(
                        "https://api.vercel.com/v2/files", headers=file_headers, content=file_bytes
                    )
                    if upload_res.status_code not in (200, 201):
                        logger.error(
                            f"[Vercel] Failed to upload a file for agent {agent_id}: HTTP {upload_res.status_code}"
                        )
                        refused[str(rel_path)] = upload_res.status_code
                    files_payload.append({"file": str(rel_path), "sha": sha1, "size": file_size})

                deploy_payload = {"name": project_name, "files": files_payload}
                if framework:
                    deploy_payload["projectSettings"] = {"framework": framework}
                if production:
                    deploy_payload["target"] = "production"
                dep_res = await client.post(
                    "https://api.vercel.com/v13/deployments", headers=headers, json=deploy_payload
                )
                if dep_res.status_code not in (200, 201):
                    failure = f"❌ Failed to trigger upload deployment: {dep_res.text}"
                    return f"{failure}\n{_not_taken(refused)}" if refused else failure
                dep_data = _response_mapping(dep_res)
                dep_id = json_as_str(dep_data.get("id"))
                dep_url = json_as_str(dep_data.get("url"))

            status = "QUEUED"
            max_polls = 60
            for _poll in range(max_polls):
                status_res = await client.get(f"https://api.vercel.com/v13/deployments/{dep_id}", headers=headers)
                if status_res.status_code == 200:
                    status_data = _response_mapping(status_res)
                    status = json_as_str(status_data.get("readyState")) or status
                    dep_url = json_as_str(status_data.get("url")) or dep_url
                    if status in ("READY", "ERROR", "CANCELED"):
                        break
                await asyncio.sleep(2.0)

            quota_summary = await agent_tools._get_vercel_quota_summary(token)
            missing = f"- **Left out** (a link, or not readable): {_named(left_out)}\n" if left_out else ""
            missing += _not_taken(refused)
            if status == "READY":
                return (
                    "✅ **Deployment triggered successfully!**\n\n"
                    f"- **URL**: https://{dep_url}\n"
                    "- **Status**: READY (Active)\n"
                    f"- **Project Name**: {project_name}\n"
                    f"- **Deployment ID**: {dep_id}\n"
                    f"{missing}"
                    "- **Protection Bypass**: Disabled (Automatically turned off for automated debugging)\n\n"
                    f"{quota_summary}"
                )
            return (
                f"⚠️ **Deployment state**: {status}\n"
                f"- **URL**: https://{dep_url}\n"
                f"- **Deployment ID**: {dep_id}\n"
                f"{missing}"
                "- **Note**: Check build logs using `vercel_get_deploy_logs` to diagnose errors.\n\n"
                f"{quota_summary}"
            )
        except Exception as e:
            logger.exception("Vercel deployment failed")
            return f"❌ Failed to deploy to Vercel: {e!s}"


async def _vercel_list_deployments(agent_id: uuid.UUID, arguments: ToolArguments) -> str:
    project_name = _string_argument(arguments, "project_name")
    if not project_name:
        return "❌ Missing required argument: 'project_name'."
    token = await agent_tools._get_vercel_token(agent_id, "vercel_list_deployments")
    if token in (None, ""):
        return "❌ Vercel Access Token is not configured."

    headers = {"Authorization": f"Bearer {token}"}
    async with _httpx_client() as client:
        try:
            res = await client.get(f"https://api.vercel.com/v6/deployments?projectId={project_name}", headers=headers)
            if res.status_code == 200:
                deployments = object_list_from_row(_response_mapping(res).get("deployments"))
                if not deployments:
                    return f"No deployments found for project '{project_name}'."
                lines = [f"📋 **Deployments for {project_name}**:"]
                for dep in deployments[:10]:
                    created_at = dep.get("created")
                    if isinstance(created_at, int):
                        created_dt = datetime.fromtimestamp(created_at / 1000, UTC)
                        created_str = created_dt.strftime("%Y-%m-%d %H:%M:%S UTC")
                    else:
                        created_str = str(created_at)
                    lines.append(
                        f"- URL: https://{dep.get('url')} | "
                        f"Status: {dep.get('state')} | "
                        f"Created: {created_str} | "
                        f"ID: `{dep.get('uid')}`"
                    )
                return "\n".join(lines)
            return f"❌ Failed to retrieve deployments: {res.text}"
        except Exception as e:
            return f"❌ Error listing deployments: {e}"


async def _vercel_get_deploy_logs(agent_id: uuid.UUID, arguments: ToolArguments) -> str:
    deployment_id = _string_argument(arguments, "deployment_id")
    if not deployment_id:
        return "❌ Missing required argument: 'deployment_id'."
    if "https://" in deployment_id:
        deployment_id = deployment_id.replace("https://", "").split("/")[0]

    token = await agent_tools._get_vercel_token(agent_id, "vercel_get_deploy_logs")
    if token in (None, ""):
        return "❌ Vercel Access Token is not configured."

    headers = {"Authorization": f"Bearer {token}"}
    async with _httpx_client(timeout=30.0) as client:
        try:
            res = await client.get(f"https://api.vercel.com/v2/deployments/{deployment_id}/events", headers=headers)
            if res.status_code == 200:
                events_raw: object = json_value_from_response(res)
                events: list[object] = []
                if is_any_list(events_raw):
                    events = list(events_raw)
                elif is_str_dict(events_raw):
                    nested_events = events_raw.get("events", [])
                    if is_any_list(nested_events):
                        events = list(nested_events)
                if not events:
                    return f"No logs found for deployment '{deployment_id}'."
                log_lines: list[str] = []
                for event in events:
                    if not is_str_dict(event):
                        continue
                    payload = _nested_mapping(event.get("payload"))
                    text = payload.get("text", "") or event.get("text", "")
                    if isinstance(text, str) and text:
                        log_lines.append(text.strip())
                content = "\n".join(log_lines[-100:])
                return f"📜 **Logs for deployment {deployment_id} (last 100 lines)**:\n```\n{content}\n```"
            return f"❌ Failed to retrieve logs: {res.text}"
        except Exception as e:
            return f"❌ Error retrieving logs: {e}"
