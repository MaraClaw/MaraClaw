"""Engine-managed Docker environment for OpenClaw guest creation and restart checks."""

from pathlib import Path
from typing import Final
from uuid import UUID

from app.config import Settings
from app.records.agent import AgentRecord
from app.services.gogcli_runtime import gogcli_docker_extras
from app.services.openclaw_gateway_config import guest_engine_base_url
from app.services.storage_runtime.channel_files import drop_guest_link, read_guest_file

GUEST_STATE_PATH: Final = "/home/node/custom-state"
GATEWAY_AUTH_ENV: Final = "OPENCLAW_GATEWAY_TOKEN"


def tavily_proxy_environment(agent_id: UUID, settings: Settings) -> dict[str, str]:
    if not settings.TAVILY_PROXY_ENABLED:
        return {}

    from app.services.tavily.tokens import _proxy_token

    base = settings.TAVILY_PROXY_BASE_URL.strip().rstrip("/") or f"{guest_engine_base_url()}/api/tavily"
    return {"TAVILY_API_BASE": base, "TAVILY_API_KEY": _proxy_token(agent_id)}


def guest_environment(
    agent: AgentRecord, agent_dir: Path, settings: Settings
) -> tuple[dict[str, str], list[tuple[str, str, str]]]:
    """Resolve the launch variables and extra mounts without writing state or provisioning secrets.

    A link the guest put at its key file is removed, and it has no key then, as when the file is missing.
    """
    gogcli_env, gogcli_mounts = gogcli_docker_extras(agent, agent_dir)
    env = {
        "HOME": "/home/node",
        "OPENCLAW_HOME": "/home/node",
        "OPENCLAW_STATE_DIR": GUEST_STATE_PATH,
        "OPENCLAW_CONFIG_PATH": f"{GUEST_STATE_PATH}/openclaw.json",
        "MARACLAW_API_BASE": guest_engine_base_url(),
        **gogcli_env,
        **tavily_proxy_environment(agent.id, settings),
    }
    if isinstance(workspace_id := getattr(agent, "primary_workspace_id", None), str):
        env["PRIMARY_WORKSPACE_ID"] = workspace_id
    _ = drop_guest_link(agent_dir, ".maraclaw-gateway-key")
    try:
        key = read_guest_file(agent_dir, ".maraclaw-gateway-key", 4096).decode("utf-8").strip()
    except FileNotFoundError:
        key = ""
    if key:
        env["MARACLAW_GATEWAY_API_KEY"] = key
    return env, gogcli_mounts


def guest_environment_missing(desired: dict[str, str], configured: list[str] | None) -> bool:
    """Detect absent keys, not changed values; credentials are never compared or logged."""
    present = {entry.partition("=")[0] for entry in configured or [] if "=" in entry}
    return GATEWAY_AUTH_ENV not in present or not desired.keys() <= present
