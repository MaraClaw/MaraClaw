from collections.abc import Callable, Iterator, Sequence
from pathlib import Path

import pytest
from tests.code_workspace_fakes import CountingWorkspace

from app.core.json_types import JsonObject
from app.services.agent_tool_exec.code_exec import _sandbox_overrides
from app.services.sandbox.config import SandboxConfig, SandboxType
from app.services.tool_runtime.provenance import ConfigLayer, config_provenance, merge_layers

PLATFORM_URL = "http://10.0.0.5:8080/v1/shell/exec"
TENANT_URL = "https://tenant.example/exec"
GLOBAL_URL = "http://10.0.0.9:9000/exec"

Layers = Sequence[tuple[ConfigLayer, JsonObject]]


def platform_config() -> SandboxConfig:
    return SandboxConfig(
        type=SandboxType.SELF_HOSTED, api_url=PLATFORM_URL, api_key="platform-secret"
    ).grant_operator_endpoint()


def resolve(layers: Layers, platform: SandboxConfig | None = None) -> SandboxConfig:
    merged = merge_layers(layers)
    return SandboxConfig.from_dict(
        _sandbox_overrides(merged), platform or platform_config(), provenance=config_provenance(merged)
    )


def test_endpoint_override_does_not_inherit_platform_key() -> None:
    # Given: a platform key paired with the platform endpoint.
    # When: a plain mapping redirects the same backend to another endpoint without its own key.
    config = SandboxConfig.from_dict({"sandbox_type": "self_hosted", "api_url": TENANT_URL}, platform_config())
    # Then: the platform key does not follow the new destination.
    assert config.api_url == TENANT_URL
    assert config.api_key == ""


def test_explicit_plaintext_key_is_not_replaced_by_platform_key() -> None:
    # Given: the loader already decrypted the tenant's own key.
    # When: the tenant supplies an endpoint and key together.
    config = SandboxConfig.from_dict(
        {"sandbox_type": "self_hosted", "api_url": TENANT_URL, "api_key": "tenant-plain"}, platform_config()
    )
    # Then: the tenant's pair is kept without a second decryption attempt.
    assert config.api_key == "tenant-plain"


def test_platform_key_follows_the_platform_origin_only() -> None:
    # Given/When: a mapping that keeps the platform origin on another path, one that leaves it, and no override.
    same_origin = SandboxConfig.from_dict({"api_url": "http://10.0.0.5:8080/v1/jupyter/execute"}, platform_config())
    other_port = SandboxConfig.from_dict({"api_url": "http://10.0.0.5:9090/v1/shell/exec"}, platform_config())
    inherited = SandboxConfig.from_dict({"max_timeout": 3}, platform_config())
    # Then: only the platform origin carries the platform key.
    assert [same_origin.api_key, other_port.api_key, inherited.api_key] == ["platform-secret", "", "platform-secret"]


@pytest.mark.parametrize(
    ("layers", "expected_key"),
    [
        pytest.param(
            [
                (ConfigLayer.BUILTIN_GLOBAL, {"api_url": GLOBAL_URL, "api_key": "global-key"}),
                (ConfigLayer.TENANT, {"api_url": TENANT_URL}),
            ],
            "",
            id="tenant-endpoint-does-not-inherit-global-key",
        ),
        pytest.param(
            [
                (ConfigLayer.BUILTIN_GLOBAL, {"api_url": GLOBAL_URL, "api_key": "global-key"}),
                (ConfigLayer.TENANT, {"api_url": TENANT_URL, "api_key": "tenant-key"}),
            ],
            "tenant-key",
            id="explicit-tenant-pair-is-kept",
        ),
        pytest.param(
            [
                (ConfigLayer.TENANT, {"api_url": TENANT_URL, "api_key": "tenant-key"}),
                (ConfigLayer.AGENT, {"api_url": "https://agent.example/exec"}),
            ],
            "",
            id="agent-endpoint-does-not-inherit-tenant-key",
        ),
        pytest.param(
            [(ConfigLayer.TENANT, {"api_url": TENANT_URL}), (ConfigLayer.AGENT, {"api_key": "agent-key"})],
            "agent-key",
            id="agent-key-accompanies-the-endpoint-visible-to-it",
        ),
        pytest.param(
            [(ConfigLayer.BUILTIN_GLOBAL, {"api_key": "global-key"}), (ConfigLayer.TENANT, {"api_url": TENANT_URL})],
            "",
            id="key-issued-for-platform-endpoint-does-not-follow-tenant-endpoint",
        ),
        pytest.param(
            [(ConfigLayer.TENANT, {"api_key": "tenant-key"})],
            "tenant-key",
            id="key-without-endpoint-stays-with-the-platform-endpoint",
        ),
        pytest.param(
            [(ConfigLayer.BUILTIN_GLOBAL, {"api_key": "global-key"}), (ConfigLayer.AGENT, {"api_key": ""})],
            "platform-secret",
            id="blank-key-falls-back-to-platform-key-for-platform-endpoint",
        ),
        pytest.param(
            [(ConfigLayer.TENANT, {"api_url": TENANT_URL}), (ConfigLayer.AGENT, {"api_key": ""})],
            "",
            id="blank-key-does-not-pull-platform-key-to-tenant-endpoint",
        ),
    ],
)
def test_credentials_follow_only_the_origin_visible_where_they_were_issued(layers: Layers, expected_key: str) -> None:
    # Given: layered configuration merged with provenance captured before the merge.
    # When
    config = resolve(layers)
    # Then
    assert config.api_key == expected_key


@pytest.mark.parametrize(
    ("layers", "authorized"),
    [
        pytest.param([(ConfigLayer.BUILTIN_GLOBAL, {"api_url": GLOBAL_URL})], True, id="builtin-global-endpoint"),
        pytest.param(
            [(ConfigLayer.BUILTIN_GLOBAL, {"sandbox_type": "self_hosted"}), (ConfigLayer.AGENT, {"max_timeout": 3})],
            True,
            id="platform-endpoint-with-operator-type",
        ),
        pytest.param([(ConfigLayer.AGENT, {"max_timeout": 3})], True, id="unrelated-agent-field"),
        pytest.param([(ConfigLayer.CUSTOM_GLOBAL, {"api_url": GLOBAL_URL})], False, id="non-builtin-global-endpoint"),
        pytest.param([(ConfigLayer.TENANT, {"api_url": GLOBAL_URL})], False, id="tenant-endpoint"),
        pytest.param([(ConfigLayer.AGENT, {"api_url": PLATFORM_URL})], False, id="agent-copies-platform-endpoint"),
        pytest.param(
            [(ConfigLayer.BUILTIN_GLOBAL, {"api_url": GLOBAL_URL}), (ConfigLayer.TENANT, {"api_url": TENANT_URL})],
            False,
            id="tenant-overrides-operator-endpoint",
        ),
        pytest.param(
            [(ConfigLayer.BUILTIN_GLOBAL, {"api_url": GLOBAL_URL}), (ConfigLayer.AGENT, {"sandbox_type": "judge0"})],
            False,
            id="agent-repoints-adapter-at-operator-endpoint",
        ),
        pytest.param([(ConfigLayer.TENANT, {"sandbox_type": "judge0"})], False, id="tenant-repoints-platform-adapter"),
    ],
)
def test_private_authority_comes_only_from_operator_layers(layers: Layers, authorized: bool) -> None:
    # Given: the platform endpoint holds operator authority.
    # When
    config = resolve(layers)
    # Then: authority survives only when operator layers chose both endpoint and adapter.
    assert (config.operator_url is not None) is authorized
    assert config.operator_url in (None, config.api_url)


def test_plain_mapping_is_conservative() -> None:
    # Given: mappings without provenance, as produced by copies or test doubles.
    inherits = SandboxConfig.from_dict({"max_timeout": 3}, platform_config())
    copies_url = SandboxConfig.from_dict({"api_url": PLATFORM_URL}, platform_config())
    # Then: only values inherited from the platform keep its authority.
    assert inherits.operator_url == PLATFORM_URL
    assert copies_url.operator_url is None


def test_copying_a_loaded_mapping_drops_its_provenance() -> None:
    # Given: a loader-produced mapping that holds an operator endpoint.
    merged = merge_layers([(ConfigLayer.BUILTIN_GLOBAL, {"api_url": GLOBAL_URL})])
    copied = dict(merged)
    # When: a consumer copies it into a plain mapping.
    config = SandboxConfig.from_dict(_sandbox_overrides(copied), None, provenance=config_provenance(copied))
    # Then: the copy is untrusted.
    assert config_provenance(merged) is not None
    assert config.operator_url is None


@pytest.mark.parametrize(
    "spoof",
    [
        {"operator_url": GLOBAL_URL},
        {"_operator_url": GLOBAL_URL},
        {"grant_operator_endpoint": True, "operator": True, "private": True, "trusted": True},
        {"provenance": {"api_url": {"layer": "builtin_global", "endpoint": ""}}},
        {"layer": "builtin_global", "source": "builtin"},
    ],
)
def test_json_cannot_manufacture_authority(spoof: JsonObject) -> None:
    # Given: tenant JSON that claims operator authority alongside its own endpoint.
    layers: Layers = [(ConfigLayer.TENANT, {"api_url": GLOBAL_URL, **spoof})]
    # When
    config = resolve(layers)
    validated = SandboxConfig.model_validate({"api_url": GLOBAL_URL, **spoof})
    # Then: neither the loader path nor direct validation grants authority, and dumps carry none.
    assert config.operator_url is None
    assert validated.operator_url is None
    assert "operator_url" not in SandboxConfig(api_url=GLOBAL_URL).grant_operator_endpoint().model_dump()


def test_authority_survives_copy() -> None:
    # Given: an operator-granted configuration.
    # When
    copied = platform_config().model_copy()
    # Then: the copy keeps its authority.
    assert copied.operator_url == PLATFORM_URL


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("256m", 256 * 1024**2),
        ("1g", 1024**3),
        ("2G", 2 * 1024**3),
        ("512M", 512 * 1024**2),
        ("6144k", 6 * 1024**2),
        ("6291456", 6 * 1024**2),
    ],
)
@pytest.mark.parametrize("sandbox_type", [SandboxType.SUBPROCESS, SandboxType.DOCKER])
def test_memory_limit_grammar_accepts_bytes_and_binary_suffixes(
    value: str, expected: int, sandbox_type: SandboxType
) -> None:
    # Given / When
    config = SandboxConfig(type=sandbox_type, memory_limit=value)
    # Then: the string Docker receives is unchanged and the local ceiling is parsed once from it.
    assert config.memory_limit == value
    assert config.memory_limit_bytes == expected


@pytest.mark.parametrize(
    "value", ["12qq", "0", "0m", "-1g", "1.5g", "256mb", "1t", " 256m", "", "5m", "\u0662\u0665\u0666m", "9" * 20]
)
@pytest.mark.parametrize("sandbox_type", [SandboxType.SUBPROCESS, SandboxType.DOCKER])
def test_memory_limit_outside_the_grammar_is_a_configuration_error(value: str, sandbox_type: SandboxType) -> None:
    # Given / When / Then
    with pytest.raises(ValueError, match="memory_limit"):
        _ = SandboxConfig(type=sandbox_type, memory_limit=value)


def test_per_agent_memory_limit_outside_the_grammar_is_a_configuration_error() -> None:
    # Given: a valid platform configuration.
    # When / Then: an agent override cannot replace it with an unsupported ceiling.
    with pytest.raises(ValueError, match="memory_limit"):
        _ = SandboxConfig.from_dict({"memory_limit": "12qq"}, SandboxConfig())


def test_remote_backend_memory_value_passes_through_unparsed() -> None:
    # Given / When: Judge0 receives its own memory units.
    config = SandboxConfig(type=SandboxType.JUDGE0, memory_limit="128000")
    # Then
    assert config.memory_limit == "128000"


@pytest.fixture
def platform_memory_limit(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[str], None]]:
    from app.config import get_settings

    def configure(value: str) -> None:
        monkeypatch.setenv("SANDBOX_TYPE", "subprocess")
        monkeypatch.setenv("SANDBOX_MEMORY_LIMIT", value)
        get_settings.cache_clear()

    yield configure
    get_settings.cache_clear()


def test_platform_memory_limit_outside_the_grammar_is_a_configuration_error(
    platform_memory_limit: Callable[[str], None],
) -> None:
    from app.config import get_sandbox_config

    # Given
    platform_memory_limit("1.5g")
    # When / Then
    with pytest.raises(ValueError, match="memory_limit"):
        _ = get_sandbox_config()


@pytest.mark.parametrize("layer", ["platform", "agent"])
async def test_execute_code_reports_unsupported_memory_limit_without_launch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, platform_memory_limit: Callable[[str], None], layer: str
) -> None:
    from app.services import agent_tools

    # Given: one configuration layer sets an unsupported memory ceiling.
    selected: list[SandboxConfig] = []
    agent_config: JsonObject = {"memory_limit": "12qq"} if layer == "agent" else {}

    async def get_tool_config(agent_id: object, tool_name: str) -> JsonObject:
        return agent_config

    platform_memory_limit("12qq" if layer == "platform" else "256m")
    monkeypatch.setattr(agent_tools, "_get_tool_config", get_tool_config)
    monkeypatch.setattr("app.services.sandbox.registry.get_sandbox_backend", selected.append)
    # When
    result = await agent_tools._execute_code(None, CountingWorkspace(tmp_path), {"code": "print(1)"})
    # Then: the existing configuration error is returned and no backend is ever selected.
    assert result.startswith("\u274c Sandbox configuration error:")
    assert selected == []
