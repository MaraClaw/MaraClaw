import json
import sqlite3
from collections.abc import Sequence
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from typing import NamedTuple
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.config import get_settings
from app.core.json_types import JsonObject, JsonValue, json_loads_value, json_object_from
from app.core.stored_credentials import seal_credential
from app.dao.credential_contexts import model_key_context
from app.records.agent import AgentRecord
from app.records.llm import LLMModelRecord
from app.services import agent_manager as manager_module, enterprise_llm, guest_providers as guest_providers_module
from app.services.agent_manager import (
    OPENAI_OAUTH_PROFILE_ID,
    XAI_OAUTH_PROFILE_ID,
    AgentManager,
    _GuestModels,
    guest_model_ref,
)
from app.services.guest_providers import guest_provider_env_key, guest_provider_id
from app.services.llm.turn import ModelBundle
from app.services.openclaw_guest_config import GuestConfigWriteError, apply_guest_model
from app.services.openclaw_update_floor import STATE_DB
from openclaw_update_fakes import write_state_db


def model(name: str, provider: str = "anthropic", key: str = "sk-test") -> LLMModelRecord:
    model_id = uuid4()
    return LLMModelRecord(model_id, provider, name, seal_credential(key, model_key_context(None, model_id)), name)


@pytest.mark.parametrize(
    ("provider", "name", "expected"),
    [
        ("openai", "", None),
        ("openai", "gpt-5.4", "openai/gpt-5.4"),
        ("grok", "grok-4.8", "xai/grok-4.8"),
        ("xai", "auto", "xai/auto"),
    ],
)
def test_guest_model_ref(provider: str, name: str, expected: str | None) -> None:
    assert guest_model_ref(model(name, provider)) == expected
    assert guest_model_ref(None) is None


def test_config_defaults_to_primary_and_registers_all_models() -> None:
    manager = AgentManager.__new__(AgentManager)
    agent = AgentRecord(id=uuid4(), name="Guest", creator_id=uuid4())
    primary, fallback = model("opus", key="sk-opus"), model("gpt-5.4", "openai", "sk-gpt")
    config = manager._generate_openclaw_config(agent, primary, fallback=fallback)
    agents = config["agents"]
    assert isinstance(agents, dict)
    defaults = agents["defaults"]
    assert isinstance(defaults, dict)
    assert defaults["model"] == {"primary": "anthropic/opus", "fallbacks": ["openai/gpt-5.4"]}
    assert defaults["models"] == {
        "anthropic/opus": {"alias": "primary"},
        "openai/gpt-5.4": {"alias": "fallback"},
    }
    environment = config["env"]
    assert isinstance(environment, dict)
    variables = environment["vars"]
    assert isinstance(variables, dict)
    assert variables["ANTHROPIC_API_KEY"] == "sk-opus"
    assert variables["OPENAI_API_KEY"] == "sk-gpt"


@pytest.mark.parametrize(
    ("setting", "value", "path"),
    [
        ("OPENCLAW_THINKING_DEFAULT", "low", "thinkingDefault"),
        ("OPENCLAW_BOOTSTRAP_MAX_CHARS", 1000, "bootstrapMaxChars"),
        ("OPENCLAW_BOOTSTRAP_TOTAL_MAX_CHARS", 2000, "bootstrapTotalMaxChars"),
        ("OPENCLAW_ANTHROPIC_CACHE_RETENTION", "long", "cacheRetention"),
    ],
)
def test_experiment_rewrites_and_unset_respects_guest_ownership(
    manager: AgentManager, monkeypatch: pytest.MonkeyPatch, setting: str, value: str | int, path: str
) -> None:
    monkeypatch.setattr(manager_module.settings, "TAVILY_PROXY_ENABLED", False)
    agent = AgentRecord(id=uuid4(), name="Guest", creator_id=uuid4())
    primary, fallback = model("opus"), model("gpt-5.4", "openai")
    config_path = manager.write_guest_config(agent, primary=primary, fallback=fallback)
    assert config_path is not None
    baseline = config_path.read_bytes()
    monkeypatch.setattr(manager_module.settings, setting, value)
    manager.write_guest_config(agent, primary=primary, fallback=fallback)
    defaults = json.loads(config_path.read_bytes())["agents"]["defaults"]
    if path == "cacheRetention":
        assert defaults["models"]["anthropic/opus"]["params"][path] == value
        assert "params" not in defaults["models"]["openai/gpt-5.4"]
    else:
        assert defaults[path] == value
    monkeypatch.setattr(manager_module.settings, setting, None)
    manager.write_guest_config(agent, primary=primary, fallback=fallback)
    if path == "cacheRetention":
        assert config_path.read_bytes() == baseline
    else:
        assert json.loads(config_path.read_bytes())["agents"]["defaults"][path] == value


@pytest.mark.parametrize(
    ("setting", "path"),
    [
        ("OPENCLAW_THINKING_DEFAULT", "thinkingDefault"),
        ("OPENCLAW_BOOTSTRAP_MAX_CHARS", "bootstrapMaxChars"),
        ("OPENCLAW_BOOTSTRAP_TOTAL_MAX_CHARS", "bootstrapTotalMaxChars"),
    ],
)
def test_explicit_experiment_overrides_existing_guest_default(
    manager: AgentManager, monkeypatch: pytest.MonkeyPatch, setting: str, path: str
) -> None:
    agent = AgentRecord(id=uuid4(), name="Guest", creator_id=uuid4())
    custom = "high" if path == "thinkingDefault" else 12000
    override = "off" if path == "thinkingDefault" else 1000
    config_path = manager._agent_dir(agent.id) / "openclaw.json"
    config_path.write_text(json.dumps({"agents": {"defaults": {path: custom}}}), encoding="utf-8")
    monkeypatch.setattr(manager_module.settings, setting, None)
    manager.write_guest_config(agent, primary=None)
    assert json.loads(config_path.read_bytes())["agents"]["defaults"][path] == custom

    monkeypatch.setattr(manager_module.settings, setting, override)
    manager.write_guest_config(agent, primary=None)
    assert json.loads(config_path.read_bytes())["agents"]["defaults"][path] == override


@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("OPENCLAW_THINKING_DEFAULT", "invalid"),
        ("OPENCLAW_ANTHROPIC_CACHE_RETENTION", "short"),
        ("OPENCLAW_BOOTSTRAP_MAX_CHARS", 0),
        ("OPENCLAW_BOOTSTRAP_TOTAL_MAX_CHARS", -1),
        ("OPENCLAW_GUEST_RESOURCE_PROFILE", "turbo"),
    ],
)
def test_experiment_settings_reject_invalid_values(setting, value):
    with pytest.raises(ValidationError):
        type(get_settings()).model_validate({**get_settings().model_dump(), setting: value})


def test_unset_experiments_keep_original_generated_json_bytes(monkeypatch):
    settings = manager_module.settings
    monkeypatch.setattr(settings, "TAVILY_PROXY_ENABLED", False)
    monkeypatch.setattr(settings, "OPENCLAW_ENGINE_BASE_URL", "http://maraclaw-engine:8000")
    agent = AgentRecord(id=uuid4(), name="Guest", creator_id=uuid4())
    actual = AgentManager.__new__(AgentManager)._generate_openclaw_config(agent, None, gateway_token="test-token")
    expected = {
        "agents": {
            "defaults": {
                "workspace": "${OPENCLAW_STATE_DIR}/workspace",
                "model": {"primary": "openai/gpt-6.2-sol"},
                "modelPolicy": {"allow": ["openai/gpt-6.2-sol"]},
                "subagents": {
                    "maxSpawnDepth": 1,
                    "maxChildrenPerAgent": 2,
                    "maxConcurrent": 2,
                    "runTimeoutSeconds": 900,
                },
                "embeddedAgent": {"cyberFailover": {"mode": "off"}},
            }
        },
        "plugins": {"entries": {"skill-workshop": {"config": {"autonomous": {"mode": "off"}}}}},
        "meta": {"migrations": {"skillWorkshopPlugin": True}},
        "gateway": {
            "mode": "local",
            "bind": "lan",
            "port": 18789,
            "auth": {"mode": "token", "token": "test-token"},
            "controlUi": {"enabled": False, "allowedOrigins": ["http://localhost:18789", "http://127.0.0.1:18789"]},
        },
        "env": {"vars": {"MARACLAW_API_BASE": "http://maraclaw-engine:8000"}},
        "skills": {
            "load": {"extraDirs": ["/home/node/.openclaw/skills"]},
            "entries": {
                "tavily-search": {"enabled": False, "env": {}},
                "tavily-crawl": {"enabled": False, "env": {}},
                "control-ui": {"enabled": False},
                "create-template": {"enabled": False},
            },
            "limits": {"maxSkillsPromptChars": 32000},
        },
        "tools": {
            "deny": [
                "web_search",
                "web_fetch",
                "skill_workshop",
                "automations",
                "sessions_create",
                "skill_library",
                "intent",
            ],
            "web": {"search": {"enabled": False}, "fetch": {"enabled": False}},
            "sessions": {"visibility": "self"},
            "toolSearch": {
                "exclude": [
                    {"source": "openclaw", "name": "knowledge_remember"},
                    {"source": "openclaw", "name": "knowledge_grep"},
                    {"source": "openclaw", "name": "knowledge_lookup"},
                    {"source": "openclaw", "name": "knowledge_record"},
                    {"source": "openclaw", "name": "knowledge_correct"},
                    {"source": "openclaw", "name": "deep_research"},
                ]
            },
            "codeMode": {"enabled": True, "executor": "quickjs"},
        },
    }
    assert json.dumps(actual, indent=2).encode() == json.dumps(expected, indent=2).encode()


@pytest.fixture
def manager(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AgentManager:
    value = AgentManager.__new__(AgentManager)
    monkeypatch.setattr(value, "_agent_dir", lambda _id: tmp_path)
    manager_module._guest_config_fingerprints.clear()
    return value


def test_write_skips_missing_directory(manager: AgentManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(manager, "_agent_dir", lambda _id: tmp_path / "missing")
    agent = AgentRecord(id=uuid4(), name="Guest", creator_id=uuid4())
    assert manager.write_guest_config(agent, primary=None) is None


def test_write_preserves_unchanged_config(manager: AgentManager) -> None:
    agent = AgentRecord(id=uuid4(), name="Guest", creator_id=uuid4())
    primary = model("opus")
    path = manager.write_guest_config(agent, primary=primary, selected=primary)
    assert path is not None
    path.write_text("sentinel-unchanged", encoding="utf-8")
    assert manager.write_guest_config(agent, primary=primary, selected=primary) == path
    assert path.read_text(encoding="utf-8") == "sentinel-unchanged"


def test_write_rotates_credentials_without_changing_model(manager: AgentManager) -> None:
    agent = AgentRecord(id=uuid4(), name="Guest", creator_id=uuid4())
    primary = model("opus", key="sk-old")
    path = manager.write_guest_config(agent, primary=primary, selected=primary)
    assert path is not None
    rotated = replace(
        primary, api_key_encrypted=seal_credential("sk-new", model_key_context(primary.tenant_id, primary.id))
    )
    assert manager.write_guest_config(agent, primary=rotated, selected=rotated) == path
    assert "sk-new" in path.read_text(encoding="utf-8")


def test_write_lists_every_slot_and_defaults_to_primary(manager: AgentManager) -> None:
    agent = AgentRecord(id=uuid4(), name="Guest", creator_id=uuid4())
    primary, fallback = model("opus"), model("haiku")
    path = manager.write_guest_config(agent, primary=primary, fallback=fallback, selected=fallback)
    assert path is not None
    written = path.read_text(encoding="utf-8")
    assert '"primary": "anthropic/opus"' in written
    assert '"alias": "fallback"' in written


def test_alternating_selected_slots_write_the_config_once(
    manager: AgentManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = AgentRecord(id=uuid4(), name="Guest", creator_id=uuid4())
    primary, fallback = model("opus"), model("haiku")
    writes = Mock(wraps=manager._atomic_write_json)
    monkeypatch.setattr(manager, "_atomic_write_json", writes)
    path = manager.write_guest_config(agent, primary=primary, fallback=fallback, selected=primary)
    assert path is not None
    for selected in (fallback, primary, fallback):
        assert manager.write_guest_config(agent, primary=primary, fallback=fallback, selected=selected) == path
    openclaw_writes = [call for call in writes.call_args_list if call.args[0] / call.args[1] == path]
    assert len(openclaw_writes) == 1
    assert '"primary": "anthropic/opus"' in path.read_text(encoding="utf-8")


def generated(
    manager: AgentManager,
    primary: LLMModelRecord,
    fallback: LLMModelRecord | None = None,
    *,
    catalog: Sequence[LLMModelRecord] = (),
) -> JsonObject:
    agent = AgentRecord(id=uuid4(), name="Guest", creator_id=uuid4())
    return manager._generate_openclaw_config(
        agent, primary, fallback=fallback, catalog=catalog, gateway_token="test-token"
    )


@pytest.mark.parametrize(
    ("provider", "default"),
    [
        ("openai", "https://api.openai.com/v1/"),
        ("grok", "https://api.x.ai/v1"),
        ("openrouter", "https://openrouter.ai/api/v1"),
    ],
)
def test_a_bundled_provider_at_its_default_endpoint_leaves_the_generated_config_byte_identical(
    manager: AgentManager, monkeypatch: pytest.MonkeyPatch, provider: str, default: str
) -> None:
    monkeypatch.setattr(manager_module.settings, "TAVILY_PROXY_ENABLED", False)
    plain = model("m1", provider, "sk-test")
    prefilled = replace(plain, base_url=default)

    assert json.dumps(generated(manager, prefilled), indent=2) == json.dumps(generated(manager, plain), indent=2)
    assert "models" not in generated(manager, prefilled)


def test_a_custom_endpoint_adds_the_providers_block_and_nothing_else(
    manager: AgentManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(manager_module.settings, "TAVILY_PROXY_ENABLED", False)
    plain = model("m1", "custom", "sk-test")
    redirected = replace(plain, base_url="https://llm.example/v1")

    config = generated(manager, redirected)
    expected = generated(manager, plain)

    assert config.pop("models") == {
        "providers": {
            "custom": {
                "baseUrl": "https://llm.example/v1",
                "api": "openai-completions",
                "apiKey": "${CUSTOM_API_KEY}",
                "models": [{"id": "m1", "name": "m1", "reasoning": False}],
            }
        }
    }
    assert config == expected
    assert json_object_from(json_object_from(config["env"])["vars"])["CUSTOM_API_KEY"] == "sk-test"


def test_a_keyless_custom_endpoint_gets_an_entry_without_a_key_reference(
    manager: AgentManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(manager_module.settings, "TAVILY_PROXY_ENABLED", False)
    keyless = replace(model("m1", "custom", "sk-unused"), api_key_encrypted="", base_url="http://llm.example:8000/v1")

    config = generated(manager, keyless)

    entry = json_object_from(json_object_from(json_object_from(config["models"])["providers"])["custom"])
    assert entry["baseUrl"] == "http://llm.example:8000/v1"
    assert "apiKey" not in entry
    assert "CUSTOM_API_KEY" not in json_object_from(json_object_from(config["env"])["vars"])


def test_a_keyed_responses_row_authenticates_through_an_underscore_env_var(
    manager: AgentManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(manager_module.settings, "TAVILY_PROXY_ENABLED", False)
    row = replace(model("m1", "openai-response", "sk-test"), base_url="https://llm.example/v1")

    config = generated(manager, row)

    variables = json_object_from(json_object_from(config["env"])["vars"])
    entry = json_object_from(json_object_from(json_object_from(config["models"])["providers"])["openai-response"])
    assert entry["apiKey"] == "${OPENAI_RESPONSE_API_KEY}"
    assert variables["OPENAI_RESPONSE_API_KEY"] == "sk-test"
    assert "OPENAI-RESPONSE_API_KEY" not in variables


def test_a_keyless_responses_row_gets_neither_the_env_var_nor_the_reference(
    manager: AgentManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(manager_module.settings, "TAVILY_PROXY_ENABLED", False)
    row = replace(model("m1", "openai-response", ""), base_url="https://llm.example/v1")

    config = generated(manager, row)

    entry = json_object_from(json_object_from(json_object_from(config["models"])["providers"])["openai-response"])
    assert "apiKey" not in entry
    assert "OPENAI_RESPONSE_API_KEY" not in json_object_from(json_object_from(config["env"])["vars"])


URL = "https://llm.example/v1"
AZURE_URL = "https://res.openai.azure.com/openai/v1"
XAI_KEY = "xai-console-key-0123456789"
POLICY_CASES: dict[str, dict[str, object]] = {
    "untouched": {},
    "vision": {"supports_vision": True},
    "effort-none": {"reasoning_effort": "none"},
    "vision-effort-none": {"supports_vision": True, "reasoning_effort": "none"},
    "effort-high": {"reasoning_effort": "high"},
    "max-tokens": {"max_output_tokens": 4096},
    "custom-url": {"base_url": URL},
    "keyless": {"api_key_encrypted": ""},
}
DEEPSEEK_COMPAT: JsonObject = {"supportedReasoningEfforts": ["low", "medium", "high", "xhigh", "max"]}
QWEN_COMPAT: JsonObject = {"thinkingFormat": "qwen"}
RESPONSES_COMPAT: JsonObject = {
    "supportsReasoningEffort": True,
    "supportedReasoningEfforts": ["none", "low", "medium", "high", "xhigh", "max"],
    "reasoningEffortMap": {"off": "none"},
}


class Shape(NamedTuple):
    guest: str
    var: str
    form: str
    key: str = "sk-test"
    url: str = ""
    api: str = "openai-completions"
    compat: JsonObject | None = None
    placeholder: str = ""
    keyless_auth: bool = False
    url_required: bool = False
    redirect: bool = True
    off_reasoning: bool = False


SHAPES = {
    "openai": Shape("openai", "OPENAI_API_KEY", "declare"),
    "openrouter": Shape("openrouter", "OPENROUTER_API_KEY", "declare", off_reasoning=True),
    "anthropic": Shape("anthropic", "ANTHROPIC_API_KEY", "declare"),
    "gemini": Shape("google", "GEMINI_API_KEY", "declare", redirect=False),
    "grok": Shape("xai", "XAI_API_KEY", "redirect", key=XAI_KEY),
    "minimax": Shape("minimax", "MINIMAX_API_KEY", "none"),
    "deepseek": Shape(
        "deepseek",
        "DEEPSEEK_API_KEY",
        "full",
        url="https://api.deepseek.com/v1",
        compat=DEEPSEEK_COMPAT,
        off_reasoning=True,
    ),
    "qwen": Shape(
        "qwen",
        "QWEN_API_KEY",
        "full",
        url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        compat=QWEN_COMPAT,
        off_reasoning=True,
    ),
    "openai-response": Shape(
        "openai-response",
        "OPENAI_RESPONSE_API_KEY",
        "full",
        url="https://api.openai.com/v1",
        api="openai-responses",
        compat=RESPONSES_COMPAT,
        off_reasoning=True,
    ),
    "kimi": Shape("kimi", "KIMI_API_KEY", "full", url="https://api.moonshot.cn/v1"),
    "zhipu": Shape("zhipu", "ZHIPU_API_KEY", "full", url="https://api.z.ai/api/paas/v4"),
    "baidu": Shape("baidu", "BAIDU_API_KEY", "full", url="https://qianfan.baidubce.com/v2"),
    "custom": Shape("custom", "CUSTOM_API_KEY", "full", url=URL, keyless_auth=True, url_required=True),
    "vllm": Shape("vllm", "VLLM_API_KEY", "full", url="http://localhost:8000/v1", placeholder="vllm-local"),
    "sglang": Shape("sglang", "SGLANG_API_KEY", "full", url="http://localhost:30000/v1", placeholder="sglang-local"),
    "ollama": Shape(
        "ollama", "OLLAMA_API_KEY", "full", url="http://localhost:11434", api="ollama", placeholder="ollama-local"
    ),
    "azure": Shape("azure", "AZURE_API_KEY", "full", url=AZURE_URL, api="openai-responses", url_required=True),
}


def expected_policy(provider: str, case: str) -> tuple[dict[str, object], JsonObject, JsonObject]:
    """The row fields, the ``models.providers`` object and the key variables the policy table gives for one case."""
    shape = SHAPES[provider]
    fields = dict(POLICY_CASES[case])
    if shape.url_required:
        fields["base_url"] = None if case == "untouched" else shape.url
    keyed = case != "keyless"
    env: JsonObject = {shape.var: shape.key} if keyed else ({shape.var: shape.placeholder} if shape.placeholder else {})
    effort = fields.get("reasoning_effort")
    above_none = effort is not None and effort != "none"
    declared = case in ("max-tokens", "vision", "vision-effort-none") or above_none
    model: JsonObject = {"id": "m1", "name": "m1"}
    if case == "max-tokens":
        model["maxTokens"] = 4096
    if case in ("vision", "vision-effort-none"):
        model["input"] = ["text", "image"]
    if above_none or (effort is not None and shape.off_reasoning):
        model["reasoning"] = True
    elif shape.form == "full" and shape.api == "openai-completions":
        model["reasoning"] = False
    if effort is not None and shape.compat is not None:
        model["compat"] = shape.compat
    models: list[JsonValue] = [model]
    moved = case == "custom-url"
    if shape.form == "none" or (shape.form == "redirect" and not moved):
        return fields, {}, env
    if shape.form == "redirect":
        return fields, {shape.guest: {"baseUrl": URL}}, env
    if shape.form == "declare":
        entry: JsonObject = {"baseUrl": URL} if moved and shape.redirect else {}
        if declared:
            entry["models"] = models
        return fields, {shape.guest: entry} if entry else {}, env
    if shape.url_required and case == "untouched":
        return fields, {}, env
    url = URL if moved and not shape.url_required else shape.url
    entry = {"baseUrl": url.removesuffix("/v1") if shape.api == "ollama" else url, "api": shape.api}
    if keyed or shape.placeholder:
        entry["apiKey"] = "${" + shape.var + "}"
    elif shape.keyless_auth:
        entry["auth"] = "none"
    entry["models"] = models
    return fields, {shape.guest: entry}, env


@pytest.mark.parametrize("case", list(POLICY_CASES))
@pytest.mark.parametrize("provider", list(SHAPES))
def test_every_policy_row_writes_exactly_its_entry_and_its_keys(
    manager: AgentManager, monkeypatch: pytest.MonkeyPatch, provider: str, case: str
) -> None:
    # Given one row of a provider, touched in one way.
    monkeypatch.setattr(manager_module.settings, "TAVILY_PROXY_ENABLED", False)
    fields, providers, env = expected_policy(provider, case)
    row = replace(model("m1", provider, SHAPES[provider].key), **fields)

    # When the guest config is generated.
    config = generated(manager, row)

    # Then ``models.providers`` and the key variables are exactly what the policy table says.
    assert providers_of(config) == providers
    assert {name: value for name, value in variables_of(config).items() if name != "MARACLAW_API_BASE"} == env


def test_a_gemini_row_is_a_google_model_in_the_refs_the_policy_and_the_key(
    manager: AgentManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a Gemini row.
    monkeypatch.setattr(manager_module.settings, "TAVILY_PROXY_ENABLED", False)
    row = model("gemini-3.7-flash", "gemini", "sk-gemini")

    # When the guest config is generated.
    config = generated(manager, row)

    # Then OpenClaw's google plugin id prefixes every ref, and the key keeps its GEMINI_API_KEY name.
    defaults = json_object_from(json_object_from(config["agents"])["defaults"])
    assert guest_model_ref(row) == "google/gemini-3.7-flash"
    assert defaults["model"] == {"primary": "google/gemini-3.7-flash"}
    assert defaults["modelPolicy"] == {"allow": ["google/gemini-3.7-flash"]}
    assert alias_entries(config) == {"google/gemini-3.7-flash": {"alias": "primary"}}
    assert variables_of(config)["GEMINI_API_KEY"] == "sk-gemini"
    assert "models" not in config


def test_a_keyed_row_of_a_local_server_beats_the_placeholder_of_a_keyless_one(
    manager: AgentManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(manager_module.settings, "TAVILY_PROXY_ENABLED", False)
    keyless = model("a", "vllm", "")
    keyed = model("b", "vllm", "sk-real")

    config = generated(manager, keyless, keyed)

    assert variables_of(config)["VLLM_API_KEY"] == "sk-real"
    assert json_object_from(providers_of(config)["vllm"])["apiKey"] == "${VLLM_API_KEY}"


def test_a_keyless_catalog_row_of_a_local_server_gets_its_placeholder_and_entry(
    manager: AgentManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(manager_module.settings, "TAVILY_PROXY_ENABLED", False)
    primary = model("opus", "anthropic", "sk-opus")
    listed = model("m1", "ollama", "")

    config = generated(manager, primary, catalog=(listed,))

    assert variables_of(config)["OLLAMA_API_KEY"] == "ollama-local"
    assert providers_of(config) == {
        "ollama": {
            "baseUrl": "http://localhost:11434",
            "api": "ollama",
            "apiKey": "${OLLAMA_API_KEY}",
            "models": [{"id": "m1", "name": "m1"}],
        }
    }


def test_the_declarations_of_a_provider_a_subscription_signs_in_to_are_withheld_with_its_endpoint(
    manager: AgentManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a ChatGPT subscription primary and an API-key fallback of the same provider that declares vision.
    monkeypatch.setattr(manager_module.settings, "TAVILY_PROXY_ENABLED", False)
    chatgpt = subscription("openai", "chatgpt_subscription", "gpt-5.6-terra")
    keyed = replace(model("gpt-6.2-sol", "openai", "sk-key"), supports_vision=True)

    # When the guest config is generated.
    config = generated(manager, chatgpt, keyed)

    # Then the guest keeps OpenClaw's own openai entry and still receives the key.
    assert "models" not in config
    assert variables_of(config)["OPENAI_API_KEY"] == "sk-key"


def test_a_catalog_of_declarations_gives_the_same_text_and_fingerprint_in_any_order(
    manager: AgentManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a catalog whose rows declare vision, efforts and max tokens, two of them under one model name.
    monkeypatch.setattr(manager_module.settings, "TAVILY_PROXY_ENABLED", False)
    primary = model("opus", "anthropic", "sk-opus")
    catalog = [
        replace(model("a", "openai", "sk-a"), supports_vision=True, reasoning_effort="high"),
        replace(model("a", "openai", "sk-a"), max_output_tokens=4096),
        replace(model("b", "deepseek", "sk-b"), reasoning_effort="none", max_output_tokens=2048),
        replace(model("c", "vllm", ""), supports_vision=True),
        replace(model("d", "ollama", "sk-d"), base_url=URL),
    ]

    # When it is listed in three orders.
    orders = [catalog, list(reversed(catalog)), catalog[2:] + catalog[:2]]

    # Then the generated text and the fingerprint are the same for all of them.
    assert len({json.dumps(generated(manager, primary, catalog=order), indent=2) for order in orders}) == 1
    fingerprints = {
        manager._guest_config_fingerprint(primary=primary, fallback=None, catalog=order) for order in orders
    }
    assert len(fingerprints) == 1


def test_changing_only_the_guest_env_name_changes_the_fingerprint(
    manager: AgentManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    row = model("m1", "openai-response", "sk-test")
    current = manager._guest_config_fingerprint(primary=row, fallback=None)

    monkeypatch.setattr(
        guest_providers_module, "guest_provider_env_key", lambda provider: f"{provider.upper()}_API_KEY"
    )

    assert manager._guest_config_fingerprint(primary=row, fallback=None) != current


def test_a_key_the_guest_receives_from_the_fallback_is_not_sent_to_the_primary_proxy(
    manager: AgentManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(manager_module.settings, "TAVILY_PROXY_ENABLED", False)
    proxied = replace(model("grok-4.8", "grok", "proxy-issued-key"), base_url="https://proxy.example/v1")
    console = model("grok-4.8", "xai", "xai-console-key-0123456789")

    config = generated(manager, proxied, console)

    assert "models" not in config
    assert json_object_from(json_object_from(config["env"])["vars"])["XAI_API_KEY"] == "xai-console-key-0123456789"


def test_two_spellings_of_one_provider_never_share_a_key_across_endpoints(
    manager: AgentManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(manager_module.settings, "TAVILY_PROXY_ENABLED", False)
    first = replace(model("a", "openai-response", "sk-one"), base_url="https://one.example/v1")
    second = replace(model("b", "openai_response", "sk-two"), base_url="https://two.example/v1")

    config = generated(manager, first, second)

    providers = json_object_from(json_object_from(config["models"])["providers"])
    assert set(providers) == {"openai-response"}
    assert json_object_from(providers["openai-response"])["baseUrl"] == "https://one.example/v1"
    assert json_object_from(json_object_from(config["env"])["vars"])["OPENAI_RESPONSE_API_KEY"] == "sk-one"


def test_a_subscription_row_gets_no_endpoint(manager: AgentManager) -> None:
    subscription = replace(
        model("gpt-6.2-sol", "openai", ""), auth_kind="chatgpt_subscription", base_url="https://x.example"
    )

    assert "models" not in generated(manager, subscription)


PROXY = "https://proxy.example/v1"
SUBSCRIPTION_AND_KEYED_ROW = [
    pytest.param("openai", "chatgpt_subscription", "gpt-5.6-terra", "openai", "sk-proxy-key", id="chatgpt-openai"),
    pytest.param("grok", "grok_subscription", "grok-4.8", "xai", "xai-console-key-0123456789", id="grok-xai"),
]


def subscription(provider: str, auth_kind: str, name: str) -> LLMModelRecord:
    return replace(model(name, provider, ""), auth_kind=auth_kind)


def store_oauth_profiles(agent_dir: Path, *profile_ids: str) -> None:
    """The state a migrated OAuth profile leaves in the guest."""
    database = agent_dir / "state" / "openclaw.sqlite"
    database.parent.mkdir(parents=True, exist_ok=True)
    store = json.dumps({"version": 1, "profiles": {profile_id: {} for profile_id in profile_ids}})
    with closing(sqlite3.connect(database)) as db, db:
        _ = db.execute("CREATE TABLE config_machine_state (state_key TEXT PRIMARY KEY, value_json TEXT NOT NULL)")
        _ = db.execute("INSERT INTO config_machine_state VALUES ('authProfiles.store', ?)", (store,))


def providers_of(config: JsonObject) -> JsonObject:
    models = config.get("models")
    return json_object_from(json_object_from(models)["providers"]) if models is not None else {}


def alias_entries(config: JsonObject) -> JsonObject:
    defaults = json_object_from(json_object_from(config["agents"])["defaults"])
    return json_object_from(defaults.get("models"))


@pytest.mark.parametrize(("provider", "auth_kind", "name", "keyed_provider", "key"), SUBSCRIPTION_AND_KEYED_ROW)
def test_a_keyed_row_on_a_proxy_is_the_only_row_that_moves_its_provider_off_the_default_endpoint(
    manager: AgentManager,
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
    auth_kind: str,
    name: str,
    keyed_provider: str,
    key: str,
) -> None:
    monkeypatch.setattr(manager_module.settings, "TAVILY_PROXY_ENABLED", False)
    keyed = replace(model("m1", keyed_provider, key), base_url=PROXY)

    assert providers_of(generated(manager, keyed)) == {guest_provider_id(keyed_provider): {"baseUrl": PROXY}}
    assert "models" not in generated(manager, subscription(provider, auth_kind, name), None)
    assert "auth" not in generated(manager, keyed)


@pytest.mark.parametrize(("provider", "auth_kind", "name", "keyed_provider", "key"), SUBSCRIPTION_AND_KEYED_ROW)
@pytest.mark.parametrize("subscription_first", [True, False], ids=["subscription-first", "keyed-first"])
def test_a_subscription_row_keeps_the_default_endpoint_of_the_provider_it_signs_in_to(
    manager: AgentManager,
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
    auth_kind: str,
    name: str,
    keyed_provider: str,
    key: str,
    subscription_first: bool,
) -> None:
    monkeypatch.setattr(manager_module.settings, "TAVILY_PROXY_ENABLED", False)
    signing_in = subscription(provider, auth_kind, name)
    keyed = replace(model("m1", keyed_provider, key), base_url=PROXY)
    primary, fallback = (signing_in, keyed) if subscription_first else (keyed, signing_in)

    config = generated(manager, primary, fallback)

    assert "models" not in config
    assert json_object_from(json_object_from(config["env"])["vars"])[guest_provider_env_key(keyed_provider)] == key


def test_a_subscription_row_leaves_the_endpoint_of_another_provider_alone(
    manager: AgentManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(manager_module.settings, "TAVILY_PROXY_ENABLED", False)
    other = replace(model("m1", "custom", "sk-test"), base_url=PROXY)

    config = generated(manager, subscription("openai", "chatgpt_subscription", "gpt-5.6-terra"), other)

    assert set(providers_of(config)) == {"custom"}


@pytest.mark.parametrize(
    ("provider", "auth_kind", "name", "profile_id", "provider_id"),
    [
        ("openai", "chatgpt_subscription", "gpt-5.6-terra", OPENAI_OAUTH_PROFILE_ID, "openai"),
        ("grok", "grok_subscription", "grok-4.8", XAI_OAUTH_PROFILE_ID, "xai"),
    ],
    ids=["chatgpt", "grok"],
)
def test_the_auth_block_names_the_provider_of_each_subscription_row(
    manager: AgentManager, provider: str, auth_kind: str, name: str, profile_id: str, provider_id: str
) -> None:
    config = generated(manager, subscription(provider, auth_kind, name))

    assert config["auth"] == {
        "profiles": {profile_id: {"provider": provider_id, "mode": "oauth"}},
        "order": {provider_id: [profile_id]},
    }


@pytest.mark.parametrize(
    ("keyed_provider", "key", "profile_id", "other_profile_id"),
    [
        ("openai", "sk-proxy-key", OPENAI_OAUTH_PROFILE_ID, XAI_OAUTH_PROFILE_ID),
        ("xai", "xai-console-key-0123456789", XAI_OAUTH_PROFILE_ID, OPENAI_OAUTH_PROFILE_ID),
    ],
)
def test_a_stored_oauth_profile_keeps_the_default_endpoint_after_its_row_is_deselected(
    manager: AgentManager,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    keyed_provider: str,
    key: str,
    profile_id: str,
    other_profile_id: str,
) -> None:
    monkeypatch.setattr(manager_module.settings, "TAVILY_PROXY_ENABLED", False)
    keyed = replace(model("m1", keyed_provider, key), base_url=PROXY)
    store_oauth_profiles(tmp_path, other_profile_id)

    assert providers_of(generated(manager, keyed)) == {keyed_provider: {"baseUrl": PROXY}}

    (tmp_path / "state" / "openclaw.sqlite").unlink()
    store_oauth_profiles(tmp_path, profile_id)

    config = generated(manager, keyed)
    assert "models" not in config
    assert "auth" not in config
    assert json_object_from(json_object_from(config["env"])["vars"])[guest_provider_env_key(keyed_provider)] == key


def test_flipping_the_auth_kind_of_a_row_changes_the_fingerprint(manager: AgentManager) -> None:
    keyed = replace(model("m1", "xai", "xai-console-key-0123456789"), base_url=PROXY)
    row = model("grok-4.8", "grok", "")

    keyed_row = manager._guest_config_fingerprint(primary=keyed, fallback=row)
    subscription_row = manager._guest_config_fingerprint(
        primary=keyed, fallback=replace(row, auth_kind="grok_subscription")
    )

    assert keyed_row != subscription_row


def test_each_assigned_subscription_row_carries_its_effort_as_the_thinking_default_of_its_model(
    manager: AgentManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a Grok subscription primary at xhigh and a ChatGPT subscription fallback at high.
    monkeypatch.setattr(manager_module.settings, "TAVILY_PROXY_ENABLED", False)
    grok = replace(subscription("grok", "grok_subscription", "grok-4.7"), reasoning_effort="xhigh")
    chatgpt = replace(subscription("openai", "chatgpt_subscription", "gpt-6.2-sol"), reasoning_effort="high")

    # When the guest config is generated.
    config = generated(manager, grok, chatgpt)

    # Then each alias entry names its own level, and nothing else differs from a config without efforts.
    entries = alias_entries(config)
    assert entries == {
        "xai/grok-4.7": {"alias": "primary", "params": {"thinking": "xhigh"}},
        "openai/gpt-6.2-sol": {"alias": "fallback", "params": {"thinking": "high"}},
    }
    for entry in entries.values():
        _ = json_object_from(entry).pop("params")
    assert config == generated(manager, replace(grok, reasoning_effort=None), replace(chatgpt, reasoning_effort=None))


@pytest.mark.parametrize(
    ("effort", "expected"),
    [("none", {"alias": "primary", "params": {"thinking": "off"}}), (None, {"alias": "primary"})],
)
def test_a_subscription_row_without_an_effort_gets_no_params_and_none_means_off(
    manager: AgentManager, monkeypatch: pytest.MonkeyPatch, effort: str | None, expected: JsonObject
) -> None:
    # Given a Grok subscription row whose effort is none or unset.
    monkeypatch.setattr(manager_module.settings, "TAVILY_PROXY_ENABLED", False)
    row = replace(subscription("grok", "grok_subscription", "grok-4.7"), reasoning_effort=effort)

    # When the guest config is generated.
    entries = alias_entries(generated(manager, row))

    # Then none becomes OpenClaw's off, and an unset effort leaves the entry bare.
    assert entries == {"xai/grok-4.7": expected}


def test_an_api_key_rows_effort_becomes_the_thinking_default_of_its_model(
    manager: AgentManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a subscription primary and an API-key fallback, both with an effort.
    monkeypatch.setattr(manager_module.settings, "TAVILY_PROXY_ENABLED", False)
    grok = replace(subscription("grok", "grok_subscription", "grok-4.7"), reasoning_effort="xhigh")
    keyed = replace(model("gpt-6.2-sol", "openai", "sk-test"), reasoning_effort="high")

    # When the guest config is generated.
    entries = alias_entries(generated(manager, grok, keyed))

    # Then both entries carry their own thinking default.
    assert entries == {
        "xai/grok-4.7": {"alias": "primary", "params": {"thinking": "xhigh"}},
        "openai/gpt-6.2-sol": {"alias": "fallback", "params": {"thinking": "high"}},
    }


@pytest.mark.parametrize(
    ("effort", "expected"),
    [("none", {"alias": "primary", "params": {"thinking": "off"}}), (None, {"alias": "primary"})],
)
def test_an_api_key_row_without_an_effort_gets_no_params_and_none_means_off(
    manager: AgentManager, monkeypatch: pytest.MonkeyPatch, effort: str | None, expected: JsonObject
) -> None:
    # Given an API-key row whose effort is none or unset.
    monkeypatch.setattr(manager_module.settings, "TAVILY_PROXY_ENABLED", False)
    row = replace(model("gpt-6.2-sol", "openai", "sk-test"), reasoning_effort=effort)

    # When the guest config is generated.
    entries = alias_entries(generated(manager, row))

    # Then none becomes OpenClaw's off, and an unset effort leaves the entry bare.
    assert entries == {"openai/gpt-6.2-sol": expected}


def test_an_api_key_rows_thinking_default_joins_the_cache_retention_of_its_entry(
    manager: AgentManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given an Anthropic API-key row with an effort while cache retention is configured.
    monkeypatch.setattr(manager_module.settings, "TAVILY_PROXY_ENABLED", False)
    monkeypatch.setattr(manager_module.settings, "OPENCLAW_ANTHROPIC_CACHE_RETENTION", "long")
    row = replace(model("opus", "anthropic", "sk-test"), reasoning_effort="high")

    # When the guest config is generated.
    entries = alias_entries(generated(manager, row))

    # Then the entry keeps both params.
    assert entries == {"anthropic/opus": {"alias": "primary", "params": {"cacheRetention": "long", "thinking": "high"}}}


@pytest.mark.parametrize(
    ("primary_effort", "fallback_effort", "expected"),
    [
        ("high", "low", {"alias": "primary", "params": {"thinking": "high"}}),
        (None, "low", {"alias": "primary"}),
        ("none", "high", {"alias": "primary", "params": {"thinking": "off"}}),
    ],
)
def test_primary_and_fallback_on_one_ref_give_one_entry_owned_by_the_primary(
    manager: AgentManager,
    monkeypatch: pytest.MonkeyPatch,
    primary_effort: str | None,
    fallback_effort: str,
    expected: JsonObject,
) -> None:
    # Given two rows of one provider and model, each with its own effort.
    monkeypatch.setattr(manager_module.settings, "TAVILY_PROXY_ENABLED", False)
    primary = replace(model("gpt-6.2-sol", "openai", "sk-primary"), reasoning_effort=primary_effort)
    fallback = replace(model("gpt-6.2-sol", "openai", "sk-fallback"), reasoning_effort=fallback_effort)

    # When the guest config is generated.
    config = generated(manager, primary, fallback)

    # Then one entry exists, and its alias label and thinking level are the primary's.
    assert alias_entries(config) == {"openai/gpt-6.2-sol": expected}
    defaults = json_object_from(json_object_from(config["agents"])["defaults"])
    assert defaults["modelPolicy"] == {"allow": ["openai/gpt-6.2-sol"]}


def test_a_fallback_effort_the_primary_shadows_leaves_the_fingerprint_alone(manager: AgentManager) -> None:
    # Given two rows on one ref, the primary without an effort.
    primary = model("gpt-6.2-sol", "openai", "sk-primary")
    fallback = replace(model("gpt-6.2-sol", "openai", "sk-fallback"), reasoning_effort="low")

    # When only the shadowed fallback's effort changes.
    changed = replace(fallback, reasoning_effort="high")

    # Then the file would not change, so neither does the fingerprint.
    assert manager._guest_config_fingerprint(primary=primary, fallback=changed) == manager._guest_config_fingerprint(
        primary=primary, fallback=fallback
    )


def test_a_subscription_row_and_an_anthropic_row_keep_their_own_params(
    manager: AgentManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a subscription primary at xhigh and an Anthropic fallback while cache retention is configured.
    monkeypatch.setattr(manager_module.settings, "TAVILY_PROXY_ENABLED", False)
    monkeypatch.setattr(manager_module.settings, "OPENCLAW_ANTHROPIC_CACHE_RETENTION", "long")
    grok = replace(subscription("grok", "grok_subscription", "grok-4.7"), reasoning_effort="xhigh")

    # When the guest config is generated.
    entries = alias_entries(generated(manager, grok, model("opus")))

    # Then each entry carries only its own params.
    assert entries == {
        "xai/grok-4.7": {"alias": "primary", "params": {"thinking": "xhigh"}},
        "anthropic/opus": {"alias": "fallback", "params": {"cacheRetention": "long"}},
    }


def test_the_thinking_default_joins_the_params_an_entry_already_has(
    manager: AgentManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given a subscription row whose alias entry also gets cache retention (not a state the API creates).
    monkeypatch.setattr(manager_module.settings, "TAVILY_PROXY_ENABLED", False)
    monkeypatch.setattr(manager_module.settings, "OPENCLAW_ANTHROPIC_CACHE_RETENTION", "long")
    row = replace(subscription("anthropic", "chatgpt_subscription", "opus"), reasoning_effort="high")

    # When the guest config is generated.
    entries = alias_entries(generated(manager, row))

    # Then the thinking level is merged into the existing params, not written over them.
    assert entries == {"anthropic/opus": {"alias": "primary", "params": {"cacheRetention": "long", "thinking": "high"}}}


def test_changing_only_a_subscription_rows_effort_changes_the_fingerprint(manager: AgentManager) -> None:
    # Given a Grok subscription row at xhigh.
    row = replace(subscription("grok", "grok_subscription", "grok-4.7"), reasoning_effort="xhigh")
    current = manager._guest_config_fingerprint(primary=row, fallback=None)

    # When only its effort, or only an unrelated field, changes.
    # Then the effort moves the fingerprint and the unrelated field does not.
    assert manager._guest_config_fingerprint(primary=replace(row, reasoning_effort="high"), fallback=None) != current
    assert manager._guest_config_fingerprint(primary=replace(row, reasoning_effort="none"), fallback=None) != current
    assert manager._guest_config_fingerprint(primary=replace(row, label="renamed"), fallback=None) == current


def test_changing_only_an_api_key_rows_effort_changes_the_fingerprint(manager: AgentManager) -> None:
    # Given an API-key row at high.
    row = replace(model("gpt-6.2-sol", "openai", "sk-test"), reasoning_effort="high")
    current = manager._guest_config_fingerprint(primary=row, fallback=None)

    # When only its effort, or only an unrelated field, changes.
    # Then the effort moves the fingerprint and the unrelated field does not.
    assert manager._guest_config_fingerprint(primary=replace(row, reasoning_effort="low"), fallback=None) != current
    assert manager._guest_config_fingerprint(primary=replace(row, reasoning_effort="none"), fallback=None) != current
    assert manager._guest_config_fingerprint(primary=replace(row, reasoning_effort=None), fallback=None) != current
    assert manager._guest_config_fingerprint(primary=replace(row, label="renamed"), fallback=None) == current


TOGGLES = [
    pytest.param({"reasoning_effort": None}, {"reasoning_effort": "high"}, id="effort-set"),
    pytest.param({"reasoning_effort": "high"}, {"reasoning_effort": "xhigh"}, id="effort-raised"),
    pytest.param({"reasoning_effort": "high"}, {"reasoning_effort": "none"}, id="effort-none"),
    pytest.param({"reasoning_effort": "none"}, {"reasoning_effort": None}, id="effort-cleared"),
    pytest.param({"supports_vision": False}, {"supports_vision": True}, id="vision"),
    pytest.param({"max_output_tokens": None}, {"max_output_tokens": 4096}, id="max-tokens-set"),
    pytest.param({"max_output_tokens": 4096}, {"max_output_tokens": 8192}, id="max-tokens-changed"),
    pytest.param({"max_output_tokens": None}, {"max_output_tokens": 0}, id="max-tokens-zero"),
]
TOGGLED_PROVIDERS = [
    "openai",
    "openrouter",
    "anthropic",
    "gemini",
    "grok",
    "deepseek",
    "qwen",
    "openai-response",
    "kimi",
    "zhipu",
    "baidu",
    "vllm",
    "sglang",
    "ollama",
    "azure",
    "custom",
    "minimax",
]
TOGGLED_URLS = {"custom": "https://llm.example/v1", "azure": "https://res.openai.azure.com/openai/v1"}


@pytest.mark.parametrize("placement", ["assigned", "catalog"])
@pytest.mark.parametrize(("before", "after"), TOGGLES)
@pytest.mark.parametrize("provider", TOGGLED_PROVIDERS)
def test_the_fingerprint_changes_exactly_when_the_generated_config_does(
    manager: AgentManager,
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
    before: dict[str, object],
    after: dict[str, object],
    placement: str,
) -> None:
    # Given one row of each provider, assigned to the primary slot or only listed in the company catalog.
    monkeypatch.setattr(manager_module.settings, "TAVILY_PROXY_ENABLED", False)
    key = "xai-console-key-0123456789" if provider == "grok" else "sk-test"
    row = replace(model("m1", provider, key), base_url=TOGGLED_URLS.get(provider))
    anchor = model("anchor", "minimax" if provider != "minimax" else "custom", "sk-anchor")

    def state(fields: dict[str, object]) -> tuple[str, str]:
        toggled = replace(row, **fields)
        primary, catalog = (toggled, ()) if placement == "assigned" else (anchor, (toggled,))
        text = json.dumps(generated(manager, primary, None, catalog=catalog))
        return text, manager._guest_config_fingerprint(primary=primary, fallback=None, catalog=catalog)

    # When one of effort, vision or max_output_tokens is toggled.
    text_before, fingerprint_before = state(before)
    text_after, fingerprint_after = state(after)

    # Then the fingerprint moves if and only if the generated config text moves.
    assert (fingerprint_before != fingerprint_after) == (text_before != text_after)


def test_changing_only_a_subscription_rows_effort_rewrites_the_written_config(manager: AgentManager) -> None:
    # Given a written config for a Grok subscription row at xhigh.
    agent = AgentRecord(id=uuid4(), name="Guest", creator_id=uuid4())
    first = replace(subscription("grok", "grok_subscription", "grok-4.7"), reasoning_effort="xhigh")
    path = manager.write_guest_config(agent, primary=first)
    assert path is not None
    written = alias_entries(json_object_from(json_loads_value(path.read_text(encoding="utf-8"))))
    assert written["xai/grok-4.7"] == {"alias": "primary", "params": {"thinking": "xhigh"}}

    # When only the effort is edited and the same guest is written again.
    assert manager.write_guest_config(agent, primary=replace(first, reasoning_effort="high")) == path

    # Then the file carries the new level.
    written = alias_entries(json_object_from(json_loads_value(path.read_text(encoding="utf-8"))))
    assert written["xai/grok-4.7"] == {"alias": "primary", "params": {"thinking": "high"}}


def test_a_stored_profile_changes_the_fingerprint_of_a_keyed_row_on_a_proxy(manager: AgentManager) -> None:
    keyed = replace(model("m1", "xai", "xai-console-key-0123456789"), base_url=PROXY)

    without = manager._guest_config_fingerprint(primary=keyed, fallback=None)
    stored = manager._guest_config_fingerprint(primary=keyed, fallback=None, stored_oauth=frozenset({"xai"}))

    assert without != stored


def test_a_profile_stored_later_rewrites_the_config_once(
    manager: AgentManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = AgentRecord(id=uuid4(), name="Guest", creator_id=uuid4())
    keyed = replace(model("m1", "xai", "xai-console-key-0123456789"), base_url=PROXY)
    writes = Mock(wraps=manager._atomic_write_json)
    monkeypatch.setattr(manager, "_atomic_write_json", writes)
    path = manager.write_guest_config(agent, primary=keyed)
    assert path is not None
    assert PROXY in path.read_text(encoding="utf-8")

    store_oauth_profiles(tmp_path, XAI_OAUTH_PROFILE_ID)
    for _ in range(2):
        assert manager.write_guest_config(agent, primary=keyed) == path

    assert PROXY not in path.read_text(encoding="utf-8")
    assert len([call for call in writes.call_args_list if call.args[0] / call.args[1] == path]) == 2


def test_changing_only_the_base_url_rewrites_the_written_config(manager: AgentManager) -> None:
    agent = AgentRecord(id=uuid4(), name="Guest", creator_id=uuid4())
    first = replace(model("m1", "custom", "sk-test"), base_url="https://one.example/v1")
    second = replace(first, base_url="https://two.example/v1")
    path = manager.write_guest_config(agent, primary=first)
    assert path is not None
    assert "https://one.example/v1" in path.read_text(encoding="utf-8")

    assert manager.write_guest_config(agent, primary=second) == path

    written = path.read_text(encoding="utf-8")
    assert "https://two.example/v1" in written
    assert "https://one.example/v1" not in written


def test_a_base_url_the_generated_config_ignores_does_not_rewrite_it(manager: AgentManager) -> None:
    agent = AgentRecord(id=uuid4(), name="Guest", creator_id=uuid4())
    first = replace(model("gemini-3.7-flash", "gemini", "sk-test"), base_url="https://one.example")
    path = manager.write_guest_config(agent, primary=first)
    assert path is not None
    path.write_text("sentinel-unchanged", encoding="utf-8")

    assert manager.write_guest_config(agent, primary=replace(first, base_url="https://two.example")) == path

    assert path.read_text(encoding="utf-8") == "sentinel-unchanged"


def variables_of(config: JsonObject) -> JsonObject:
    return json_object_from(json_object_from(config["env"])["vars"])


def sections_of_the_assigned_rows(config: JsonObject) -> str:
    return json.dumps([config["env"], config.get("models")])


def without_the_slot_sections(config: JsonObject) -> str:
    defaults = json_object_from(json_object_from(config["agents"])["defaults"])
    kept = {name: value for name, value in defaults.items() if name not in ("model", "modelPolicy", "models")}
    return json.dumps({**config, "agents": {"defaults": kept}})


def test_a_catalog_adds_the_keys_and_entries_of_other_providers_and_leaves_the_slot_sections_assigned_only(
    manager: AgentManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(manager_module.settings, "TAVILY_PROXY_ENABLED", False)
    primary = model("opus", "anthropic", "sk-opus")
    listed = replace(model("m1", "custom", "sk-custom"), base_url="https://llm.example/v1")
    catalog = (primary, listed, model("gpt-5.4", "openai", "sk-gpt"))

    config = generated(manager, primary, catalog=catalog)

    keys = {name: value for name, value in variables_of(config).items() if name != "MARACLAW_API_BASE"}
    assert keys == {"ANTHROPIC_API_KEY": "sk-opus", "CUSTOM_API_KEY": "sk-custom", "OPENAI_API_KEY": "sk-gpt"}
    assert set(providers_of(config)) == {"custom"}
    defaults = json_object_from(json_object_from(config["agents"])["defaults"])
    assert defaults["models"] == {"anthropic/opus": {"alias": "primary"}}
    assert defaults["modelPolicy"] == {"allow": ["anthropic/opus"]}


def test_an_assigned_row_wins_the_key_and_the_endpoint_a_catalog_row_of_its_provider_also_claims(
    manager: AgentManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(manager_module.settings, "TAVILY_PROXY_ENABLED", False)
    log = Mock()
    monkeypatch.setattr(manager_module, "logger", log)
    assigned = replace(model("m1", "custom", "sk-assigned"), base_url="https://one.example/v1")
    sibling = replace(model("m2", "custom", "sk-sibling"), base_url="https://two.example/v1")

    config = generated(manager, assigned, catalog=(sibling,))

    assert variables_of(config)["CUSTOM_API_KEY"] == "sk-assigned"
    assert json_object_from(providers_of(config)["custom"])["baseUrl"] == "https://one.example/v1"
    assert sections_of_the_assigned_rows(config) == sections_of_the_assigned_rows(generated(manager, assigned))
    log.warning.assert_not_called()


def test_a_keyed_catalog_row_never_gives_a_keyless_assigned_row_its_key_or_its_endpoint(
    manager: AgentManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(manager_module.settings, "TAVILY_PROXY_ENABLED", False)
    log = Mock()
    monkeypatch.setattr(manager_module, "logger", log)
    internal = replace(model("internal-model", "custom"), api_key_encrypted="", base_url="http://10.0.0.5:8000/v1")
    saas = replace(model("saas-model", "custom", "sk-saas"), base_url="https://api.saas.example/v1")

    config = generated(manager, internal, catalog=(saas,))

    assert sections_of_the_assigned_rows(config) == sections_of_the_assigned_rows(generated(manager, internal))
    assert "CUSTOM_API_KEY" not in variables_of(config)
    assert providers_of(config) == {
        "custom": {
            "baseUrl": "http://10.0.0.5:8000/v1",
            "api": "openai-completions",
            "auth": "none",
            "models": [{"id": "internal-model", "name": "internal-model", "reasoning": False}],
        }
    }
    log.warning.assert_not_called()


@pytest.mark.parametrize(("provider", "auth_kind", "name", "keyed_provider", "key"), SUBSCRIPTION_AND_KEYED_ROW)
def test_an_api_key_catalog_row_of_the_provider_an_assigned_subscription_signs_in_to_is_left_out(
    manager: AgentManager,
    monkeypatch: pytest.MonkeyPatch,
    provider: str,
    auth_kind: str,
    name: str,
    keyed_provider: str,
    key: str,
) -> None:
    monkeypatch.setattr(manager_module.settings, "TAVILY_PROXY_ENABLED", False)
    signing_in = subscription(provider, auth_kind, name)
    listed = replace(model("m1", keyed_provider, key), base_url=PROXY)

    config = generated(manager, signing_in, catalog=(listed,))

    assert guest_provider_env_key(keyed_provider) not in variables_of(config)
    assert providers_of(config) == {}


@pytest.mark.parametrize(
    ("keyed_provider", "key", "profile_id"),
    [("openai", "sk-proxy-key", OPENAI_OAUTH_PROFILE_ID), ("xai", "xai-console-key-0123456789", XAI_OAUTH_PROFILE_ID)],
)
def test_an_api_key_catalog_row_of_a_provider_whose_profile_the_guest_stores_is_left_out(
    manager: AgentManager,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    keyed_provider: str,
    key: str,
    profile_id: str,
) -> None:
    monkeypatch.setattr(manager_module.settings, "TAVILY_PROXY_ENABLED", False)
    store_oauth_profiles(tmp_path, profile_id)
    assigned = replace(model("m2", "custom", "sk-custom"), base_url="https://llm.example/v1")
    listed = replace(model("m1", keyed_provider, key), base_url=PROXY)

    config = generated(manager, assigned, catalog=(listed,))

    assert guest_provider_env_key(keyed_provider) not in variables_of(config)
    assert set(providers_of(config)) == {"custom"}


def test_a_catalog_row_on_the_endpoint_of_an_assigned_row_adds_its_model_to_that_entry_and_nothing_else(
    manager: AgentManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(manager_module.settings, "TAVILY_PROXY_ENABLED", False)
    assigned = replace(model("m1", "custom", "sk-one"), base_url="https://one.example/v1")
    sibling = replace(model("m2", "custom", "sk-two"), base_url="https://one.example/v1")
    head = generated(manager, assigned)

    config = generated(manager, assigned, catalog=(sibling,))

    entry = json_object_from(providers_of(config)["custom"])
    assert entry.pop("models") == [
        {"id": "m1", "name": "m1", "reasoning": False},
        {"id": "m2", "name": "m2", "reasoning": False},
    ]
    head_entry = json_object_from(providers_of(head)["custom"])
    _ = head_entry.pop("models")
    assert entry == head_entry
    assert json.dumps(config["env"]) == json.dumps(head["env"])


def test_two_catalog_rows_of_an_unassigned_variable_on_other_endpoints_give_the_first_keyed_one_the_entry_silently(
    manager: AgentManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(manager_module.settings, "TAVILY_PROXY_ENABLED", False)
    log = Mock()
    monkeypatch.setattr(manager_module, "logger", log)
    one = replace(model("m1", "custom", "sk-one"), base_url="https://one.example/v1")
    two = replace(model("m2", "custom", "sk-two"), base_url="https://two.example/v1")
    first = {one.id: ("sk-one", "https://one.example/v1"), two.id: ("sk-two", "https://two.example/v1")}
    key, base_url = first[min(first, key=str)]

    config = generated(manager, model("opus"), catalog=(two, one))

    assert variables_of(config)["CUSTOM_API_KEY"] == key
    assert json_object_from(providers_of(config)["custom"])["baseUrl"] == base_url
    log.warning.assert_not_called()


def test_a_subscription_row_in_the_catalog_reaches_neither_the_env_nor_the_providers(
    manager: AgentManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(manager_module.settings, "TAVILY_PROXY_ENABLED", False)
    keyed = replace(model("m1", "custom", "sk-custom"), base_url="https://llm.example/v1")
    signing_in = replace(model("gpt-5.6-terra", "openai", "sk-sub"), auth_kind="chatgpt_subscription", base_url=PROXY)

    config = generated(manager, keyed, catalog=(keyed, signing_in))

    assert "OPENAI_API_KEY" not in variables_of(config)
    assert set(providers_of(config)) == {"custom"}
    assert "auth" not in config


def test_switching_the_slots_between_catalog_providers_changes_only_the_slot_sections(
    manager: AgentManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(manager_module.settings, "TAVILY_PROXY_ENABLED", False)
    custom = replace(model("m-custom", "custom", "sk-custom"), base_url="https://llm.example/v1")
    deep_z, deep_a = model("z-chat", "deepseek", "sk-deep"), model("a-chat", "deepseek", "sk-deep")
    gpt = replace(model("gpt-5.4", "openai", "sk-gpt"), base_url=PROXY)
    catalog = (custom, deep_z, deep_a, gpt)

    slots = ((custom, deep_z), (deep_z, custom), (gpt, custom), (deep_a, gpt))
    configs = [generated(manager, primary, fallback, catalog=catalog) for primary, fallback in slots]

    assert len({json.dumps(config["env"]) for config in configs}) == 1
    assert len({json.dumps(config["models"]) for config in configs}) == 1
    assert len({without_the_slot_sections(config) for config in configs}) == 1
    assert set(providers_of(configs[0])) == {"custom", "deepseek", "openai"}
    assert len({json.dumps(config["agents"]) for config in configs}) == len(slots)


def catalog_fingerprint(manager: AgentManager, *catalog: LLMModelRecord) -> str:
    return manager._guest_config_fingerprint(primary=None, fallback=None, catalog=catalog)


def test_the_fingerprint_changes_when_a_catalog_row_is_added_or_removed(manager: AgentManager) -> None:
    first, second = model("m1", "custom"), model("m2", "openai")
    both = catalog_fingerprint(manager, first, second)

    assert catalog_fingerprint(manager, first) != both
    assert catalog_fingerprint(manager, first, second, model("m3", "deepseek")) != both


def test_the_fingerprint_changes_when_the_key_of_a_catalog_row_is_rewritten(manager: AgentManager) -> None:
    row = model("m1", "custom", "sk-old")
    rotated = replace(row, api_key_encrypted=seal_credential("sk-new", model_key_context(row.tenant_id, row.id)))

    assert catalog_fingerprint(manager, rotated) != catalog_fingerprint(manager, row)


def test_the_fingerprint_ignores_the_order_a_catalog_was_listed_in_and_names_the_v4_format(
    manager: AgentManager,
) -> None:
    first, second = model("m1", "custom"), model("m2", "openai")
    current = catalog_fingerprint(manager, first, second)

    assert catalog_fingerprint(manager, second, first) == current
    assert current.split("|")[0] == "native-gateway-rpc-v4"


def test_the_fingerprint_ignores_catalog_rows_the_guest_leaves_out(manager: AgentManager) -> None:
    kept, left_out = model("m1", "custom", "sk-one"), model("m2", "openai", "sk-two")
    rotated = replace(
        left_out, api_key_encrypted=seal_credential("sk-new", model_key_context(left_out.tenant_id, left_out.id))
    )
    stored = frozenset({"openai"})

    def fingerprint(*catalog: LLMModelRecord, stored_oauth: frozenset[str] = stored) -> str:
        return manager._guest_config_fingerprint(
            primary=None, fallback=None, catalog=catalog, stored_oauth=stored_oauth
        )

    assert fingerprint(kept, left_out) == fingerprint(kept)
    assert fingerprint(kept, rotated) == fingerprint(kept, left_out)
    assert fingerprint(kept, left_out, stored_oauth=frozenset()) != fingerprint(kept)


def test_a_catalog_change_rewrites_the_written_config(manager: AgentManager) -> None:
    agent = AgentRecord(id=uuid4(), name="Guest", creator_id=uuid4())
    first, second = model("m1", "custom", "sk-one"), model("m2", "openai", "sk-two")
    path = manager.write_guest_config(agent, primary=None, catalog=(first,))
    assert path is not None
    assert "sk-two" not in path.read_text(encoding="utf-8")

    assert manager.write_guest_config(agent, primary=None, catalog=(first, second)) == path

    assert "sk-two" in path.read_text(encoding="utf-8")


async def test_the_async_write_reads_the_catalog_of_the_agents_company(
    manager: AgentManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    company = uuid4()
    agent = AgentRecord(id=uuid4(), name="Guest", creator_id=uuid4(), tenant_id=company)
    catalog = AsyncMock(return_value=(model("m1", "custom", "sk-listed"),))
    monkeypatch.setattr(enterprise_llm, "company_provider_catalog", catalog)

    path = await manager.write_guest_config_async(agent, primary=None)

    catalog.assert_awaited_once_with(company)
    assert path is not None
    assert "sk-listed" in path.read_text(encoding="utf-8")


def test_a_start_installs_the_catalog_it_loaded_into_the_guest_config(manager: AgentManager, tmp_path: Path) -> None:
    agent = AgentRecord(id=uuid4(), name="Guest", creator_id=uuid4())

    manager._install_guest_config(agent, _GuestModels(None, None, (model("m1", "custom", "sk-listed"),)), tmp_path)

    assert "sk-listed" in (tmp_path / "openclaw.json").read_text(encoding="utf-8")


RESOURCE_PROFILE = "OPENCLAW_GUEST_RESOURCE_PROFILE"


def generated_gateway(manager: AgentManager) -> JsonObject:
    agent = AgentRecord(id=uuid4(), name="Guest", creator_id=uuid4())
    gateway = manager._generate_openclaw_config(agent, None, gateway_token="test-token")["gateway"]
    assert isinstance(gateway, dict)
    return gateway


def written_gateway(path: Path) -> JsonObject:
    return json_object_from(json_object_from(json_loads_value(path.read_text(encoding="utf-8")))["gateway"])


def test_an_unset_resource_profile_writes_no_key_even_for_current_state(manager: AgentManager, tmp_path: Path) -> None:
    write_state_db(tmp_path, "2026.12.1")
    assert "resources" not in generated_gateway(manager)


@pytest.mark.parametrize(
    ("written_by", "resources"),
    [("2026.12.1", {"profile": "lean"}), ("2026.12.2", {"profile": "lean"}), ("2026.11.13", None), (None, None)],
    ids=["the floor itself", "newer", "older", "no state database"],
)
def test_the_resource_profile_is_written_only_for_state_last_opened_by_12_1_or_newer(
    manager: AgentManager,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    written_by: str | None,
    resources: JsonObject | None,
) -> None:
    monkeypatch.setattr(manager_module.settings, RESOURCE_PROFILE, "lean")
    if written_by is not None:
        write_state_db(tmp_path, written_by)
    assert generated_gateway(manager).get("resources") == resources


def test_the_resource_profile_is_omitted_when_the_state_database_is_unreadable(
    manager: AgentManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(manager_module.settings, RESOURCE_PROFILE, "lean")
    (tmp_path / STATE_DB).parent.mkdir(parents=True)
    (tmp_path / STATE_DB).write_bytes(b"not a sqlite database" * 100)
    assert "resources" not in generated_gateway(manager)


def test_changing_the_resource_profile_setting_rewrites_the_written_config(
    manager: AgentManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = AgentRecord(id=uuid4(), name="Guest", creator_id=uuid4())
    write_state_db(tmp_path, "2026.12.1")
    path = manager.write_guest_config(agent, primary=None)
    assert path is not None
    assert "resources" not in written_gateway(path)
    for profile in ("standard", "lean"):
        monkeypatch.setattr(manager_module.settings, RESOURCE_PROFILE, profile)
        assert manager.write_guest_config(agent, primary=None) == path
        assert written_gateway(path)["resources"] == {"profile": profile}


def test_state_that_reaches_12_1_gets_the_profile_at_the_next_write(
    manager: AgentManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(manager_module.settings, RESOURCE_PROFILE, "lean")
    agent = AgentRecord(id=uuid4(), name="Guest", creator_id=uuid4())
    write_state_db(tmp_path, "2026.11.13")
    path = manager.write_guest_config(agent, primary=None)
    assert path is not None
    assert "resources" not in written_gateway(path)
    (tmp_path / STATE_DB).unlink()
    write_state_db(tmp_path, "2026.12.1")
    assert manager.write_guest_config(agent, primary=None) == path
    assert written_gateway(path)["resources"] == {"profile": "lean"}


@pytest.mark.parametrize(
    "failure", [OSError("private path"), ValueError("private config"), RuntimeError("private bug")]
)
async def test_config_write_failure_preserves_private_cause_without_exposing_it(
    monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    agent = AgentRecord(id=uuid4(), name="Guest", creator_id=uuid4())
    primary = model("opus")
    monkeypatch.setattr(manager_module.agent_manager, "write_guest_config", Mock(side_effect=failure))
    with pytest.raises(GuestConfigWriteError) as raised:
        await apply_guest_model(agent, ModelBundle(primary=primary), primary)
    assert raised.value.__cause__ is failure
    assert "private" not in str(raised.value)
