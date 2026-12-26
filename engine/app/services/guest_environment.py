"""Engine-managed Docker environment for OpenClaw guest creation and restart checks."""

from collections.abc import Iterable
from pathlib import Path
from typing import Final
from uuid import UUID

from app.config import Settings
from app.records.agent import AgentRecord
from app.services.gogcli_runtime import gogcli_docker_extras
from app.services.openclaw_gateway_config import guest_engine_base_url, read_gateway_secret

GUEST_STATE_PATH: Final = "/home/node/custom-state"
AGENT_DB: Final = "agents/main/agent/openclaw-agent.sqlite"
STATE_DB: Final = "state/openclaw.sqlite"
GATEWAY_AUTH_ENV: Final = "OPENCLAW_GATEWAY_TOKEN"
GATEWAY_KEY_ENV: Final = "MARACLAW_GATEWAY_API_KEY"
GATEWAY_KEY_FILENAME: Final = ".maraclaw-gateway-key"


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

    A link or a folder the guest put at its key file makes way, and it has no key then, as when the file is missing.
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
    if key := read_gateway_secret(agent_dir, GATEWAY_KEY_FILENAME):
        env[GATEWAY_KEY_ENV] = key
    return env, gogcli_mounts


def environment_values(configured: Iterable[str]) -> dict[str, str]:
    """The variables a container was created with; a bare name in it is no variable."""
    return {name: value for name, equals, value in (entry.partition("=") for entry in configured) if equals}


def guest_environment_missing(desired: dict[str, str], configured: list[str] | None) -> bool:
    """Whether a container lacks a variable, or holds a gateway key that has been replaced since it was created.

    No other changed value counts, and none is logged.
    """
    present = environment_values(configured or [])
    return (
        GATEWAY_AUTH_ENV not in present
        or not desired.keys() <= present.keys()
        or (GATEWAY_KEY_ENV in desired and desired[GATEWAY_KEY_ENV] != present[GATEWAY_KEY_ENV])
    )
