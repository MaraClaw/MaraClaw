"""Pool rows as OpenClaw provider ids, env names and ``models.providers`` entries."""

import re
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass

from app.core.json_types import JsonObject, json_object_from
from app.records.llm import LLMModelRecord
from app.services.llm.reasoning import guest_model_compat, guest_off_needs_reasoning, normalize_reasoning_effort
from app.services.llm.registry import get_provider_spec
from app.services.service_contracts import OpenClawProviderApi, OpenClawProviderEntry, OpenClawProviderModel

__all__ = [
    "GuestEndpoint",
    "GuestEndpoints",
    "guest_provider_env_key",
    "guest_provider_id",
    "guest_provider_placeholder",
    "resolve_guest_endpoints",
]

_GUEST_PROVIDER_IDS = {"grok": "xai", "xai": "xai", "x-ai": "xai", "x_ai": "xai", "gemini": "google"}
_API_BY_PROTOCOL: Mapping[str, OpenClawProviderApi] = {
    "openai_compatible": "openai-completions",
    "openai_responses": "openai-responses",
}
_ENV_REFERENCE_NAME = re.compile(r"[A-Z][A-Z0-9_]*")


@dataclass(frozen=True, slots=True)
class _Policy:
    """How one engine provider is written under ``models.providers``.

    Without an ``api`` the OpenClaw plugin owns the wire protocol and the key: the entry holds a ``baseUrl`` only when
    ``redirect`` allows it and the row moved off the registry default, and the models of the rows that set a vision,
    max token or effort declaration only when ``declare`` allows it. With one the entry is complete: base URL, api, key
    reference and every row's model. ``placeholder`` is the key a keyless row gets, ``url_strip`` the suffix the
    guest's URL does not carry, ``url_suffix`` the suffix without which the provider gets no entry and
    ``keyless_auth`` writes ``auth: "none"`` when no key is referenced.
    """

    api: OpenClawProviderApi | None = None
    redirect: bool = True
    declare: bool = True
    placeholder: str = ""
    url_strip: str = ""
    url_suffix: str = ""
    keyless_auth: bool = False


# Providers missing here get a complete entry on the api their registry protocol maps to (deepseek, qwen, kimi, zhipu,
# baidu, openai-response); a protocol the guest cannot speak gets none.
_POLICIES: Mapping[str, _Policy] = {
    "openai": _Policy(),
    "openrouter": _Policy(),
    # The engine's own client strips /v1/messages too; the guest's transport already tolerates a trailing /v1.
    "anthropic": _Policy(url_strip="/v1/messages"),
    "gemini": _Policy(redirect=False),
    # An explicit xai model replaces the plugin's own and silently turns its reasoning off.
    "grok": _Policy(declare=False),
    # The plugin ignores the row's URL and vision flag, and speaks anthropic-messages to its own host.
    "minimax": _Policy(redirect=False, declare=False),
    "custom": _Policy("openai-completions", keyless_auth=True),
    # OpenClaw registers these three only while their key variable is set, whatever its value.
    "vllm": _Policy("openai-completions", placeholder="vllm-local"),
    "sglang": _Policy("openai-completions", placeholder="sglang-local"),
    "ollama": _Policy("ollama", placeholder="ollama-local", url_strip="/v1"),
    "azure": _Policy("openai-responses", url_suffix="/openai/v1"),
}


def guest_provider_id(provider: str) -> str:
    """OpenClaw plugin id. Grok/xAI pool rows map to ``xai`` and Gemini rows to ``google``."""
    normalized = (provider or "").strip().lower()
    return _GUEST_PROVIDER_IDS.get(normalized, normalized)


def guest_provider_env_key(provider: str) -> str:
    """Env var the guest plugin reads for this pool provider; a hyphen cannot be named in a ``${VAR}`` reference."""
    if guest_provider_id(provider) == "xai":
        return "XAI_API_KEY"
    name = (provider or "").strip()
    return f"{name.upper().replace('-', '_')}_API_KEY" if name else ""


def guest_provider_placeholder(provider: str) -> str:
    """The stand-in key a keyless row of ``provider`` gives the guest, or an empty string when its plugin needs none."""
    spec = get_provider_spec(provider)
    policy = _POLICIES.get(spec.provider) if spec is not None else None
    return policy.placeholder if policy is not None else ""


@dataclass(frozen=True, slots=True)
class GuestEndpoint:
    """One guest provider id's ``models.providers`` entry: what the pool rows of its key variable ask of the guest.

    A bundled provider (``api`` is None: its OpenClaw plugin owns the wire protocol and the key) has a ``base_url``
    only where the owning row moved it off the default, and ``models`` only for rows that declare something the plugin
    cannot know. Any other provider has a complete entry: base URL, ``api`` and ``models`` are always written.
    ``keyed`` is true when the owning row's own key (or a keyless local server's placeholder) is the one the guest
    receives under ``env_key``; ``keyless_auth`` writes ``auth: "none"`` where no key reference is written.
    """

    provider_id: str
    base_url: str
    api: OpenClawProviderApi | None
    env_key: str
    keyed: bool
    models: tuple[OpenClawProviderModel, ...]
    keyless_auth: bool = False

    def entry(self, env: Mapping[str, object], *, canonical: bool = False) -> OpenClawProviderEntry:
        entry: OpenClawProviderEntry = {}
        if self.base_url:
            entry["baseUrl"] = self.base_url
        if self.api is not None:
            entry["api"] = self.api
            if self.keyed and self.env_key in env and _ENV_REFERENCE_NAME.fullmatch(self.env_key):
                entry["apiKey"] = "${" + self.env_key + "}"
            elif self.keyless_auth:
                entry["auth"] = "none"
        if self.api is not None or self.models:
            entry["models"] = sorted(self.models, key=lambda model: model["id"]) if canonical else list(self.models)
        return entry


@dataclass(frozen=True, slots=True)
class GuestEndpoints:
    endpoints: tuple[GuestEndpoint, ...]
    conflicts: tuple[str, ...]
    withheld: tuple[str, ...] = ()

    def providers(self, env: Mapping[str, object], *, canonical: bool = False) -> JsonObject:
        """The ``models.providers`` object, empty when no row leaves its default endpoint.

        The entries follow the order the rows were given (assigned rows first, then catalog-only providers), which changes
        when the assigned slots do. ``canonical`` sorts the entries by provider id and each entry's ``models`` by model
        id, so the same rows always give the same text.
        """
        endpoints = sorted(self.endpoints, key=lambda endpoint: endpoint.provider_id) if canonical else self.endpoints
        return {
            endpoint.provider_id: json_object_from(endpoint.entry(env, canonical=canonical)) for endpoint in endpoints
        }


def resolve_guest_endpoints(
    *rows: LLMModelRecord | None,
    key_rows: Collection[LLMModelRecord],
    oauth_providers: Collection[str] = (),
    catalog: Collection[LLMModelRecord] = (),
) -> GuestEndpoints:
    """Endpoints of the rows that use the guest, one per guest key variable.

    ``key_rows`` are the rows whose key the guest receives. The one of a variable owns that variable's endpoint, so a
    key never travels to another row's URL, whichever row comes first and whichever key was skipped. Rows of the same
    variable that disagree with the owner (another endpoint, or another spelling of the provider id) get no entry
    and are reported as conflicts, which keeps today's behaviour for them.

    ``oauth_providers`` are the provider ids a subscription row signs in to. OpenClaw sends that OAuth token to an
    overridden endpoint of the same id, so those ids keep OpenClaw's own entry, declared models included, and are
    reported as withheld.

    ``catalog`` rows only add to what ``rows`` give. A variable that a row of ``rows`` uses is resolved from those rows
    alone, exactly as without a catalog, and its entry then also lists the models of the catalog rows that agree with
    its owner; the other catalog rows of that variable are ignored. A variable only the catalog uses is resolved like a
    group of ``rows``, but nothing about it is reported: conflicts and withheld ids describe ``rows`` only.
    """
    assigned = _by_variable(rows)
    listed = _by_variable(catalog)
    endpoints: list[GuestEndpoint] = []
    conflicts: list[str] = []
    withheld: list[str] = []
    for variable, group in assigned.items():
        provider_id, endpoint, disagrees = _resolve_group(group, listed.get(variable, []), key_rows)
        if disagrees:
            conflicts.append(provider_id)
        if endpoint is None:
            continue
        if endpoint.provider_id in oauth_providers:
            withheld.append(endpoint.provider_id)
        else:
            endpoints.append(endpoint)
    for variable, group in listed.items():
        if variable in assigned:
            continue
        _, endpoint, _ = _resolve_group(group, [], key_rows)
        if endpoint is not None and endpoint.provider_id not in oauth_providers:
            endpoints.append(endpoint)
    return GuestEndpoints(tuple(endpoints), tuple(conflicts), tuple(withheld))


def _by_variable(rows: Iterable[LLMModelRecord | None]) -> dict[str, list[LLMModelRecord]]:
    by_variable: dict[str, list[LLMModelRecord]] = {}
    for row in rows:
        if row is not None and guest_provider_id(row.provider):
            by_variable.setdefault(guest_provider_env_key(row.provider), []).append(row)
    return by_variable


def _resolve_group(
    group: list[LLMModelRecord], listed: list[LLMModelRecord], key_rows: Collection[LLMModelRecord]
) -> tuple[str, GuestEndpoint | None, bool]:
    """The owner's provider id, its endpoint and whether a row of ``group`` disagrees with the owner.

    The owner comes from ``group`` alone. ``listed`` rows that agree with it add their models to the endpoint.
    """
    supplier = next((row for row in group if any(row is key_row for key_row in key_rows)), None)
    owner = supplier or next((row for row in group if row.api_key_encrypted), group[0])
    provider_id = guest_provider_id(owner.provider)
    agreeing = [row for row in group if _agrees(row, owner)]
    models = [*agreeing, *(row for row in listed if _agrees(row, owner))]
    return provider_id, _endpoint(provider_id, owner, models, keyed=supplier is not None), len(agreeing) != len(group)


def _agrees(row: LLMModelRecord, owner: LLMModelRecord) -> bool:
    return guest_provider_id(row.provider) == guest_provider_id(owner.provider) and _effective_base_url(
        row
    ) == _effective_base_url(owner)


def _normalize_url(value: str | None) -> str:
    return (value or "").strip().rstrip("/")


def _effective_base_url(row: LLMModelRecord) -> str:
    spec = get_provider_spec(row.provider)
    return _normalize_url(row.base_url) or (_normalize_url(spec.default_base_url) if spec is not None else "")


def _endpoint(
    provider_id: str, owner: LLMModelRecord, rows: list[LLMModelRecord], *, keyed: bool
) -> GuestEndpoint | None:
    spec = get_provider_spec(owner.provider)
    if spec is None:
        return None
    policy = _POLICIES.get(spec.provider)
    if policy is None:
        api = _API_BY_PROTOCOL.get(spec.protocol)
        if api is None:
            return None
        policy = _Policy(api)
    if policy.api is None:
        configured = _normalize_url(owner.base_url).removesuffix(policy.url_strip)
        moved = policy.redirect and configured not in ("", _normalize_url(spec.default_base_url))
        models = _models(rows, spec.provider, None) if policy.declare else ()
        if not moved and not models:
            return None
        return GuestEndpoint(provider_id, configured if moved else "", None, "", False, models)
    base_url = _effective_base_url(owner).removesuffix(policy.url_strip)
    if not base_url or not base_url.endswith(policy.url_suffix):
        return None
    return GuestEndpoint(
        provider_id,
        base_url,
        policy.api,
        guest_provider_env_key(owner.provider),
        keyed,
        _models(rows, spec.provider, policy.api),
        policy.keyless_auth,
    )


def _models(
    rows: list[LLMModelRecord], provider: str, api: OpenClawProviderApi | None
) -> tuple[OpenClawProviderModel, ...]:
    """One model per name. Rows of one name merge: a vision flag or an effort on any counts, the largest max wins.

    A model is declared when it sets something the plugin cannot know: vision, max tokens or an effort above none.
    An entry without an ``api`` lists only those. The provider's ``compat`` goes on a model whose row sets any effort,
    ``none`` included. So does ``reasoning: true`` where the provider's off signal needs it: a declared model replaces
    the plugin's own reasoning flag, and OpenClaw sends the off signal only for a model that declares reasoning.
    Elsewhere an effort above none alone declares it.

    An ``openai-completions`` model that declares none gets ``reasoning: false``. Without the key OpenClaw keeps the
    thinking such a model streams and sends it back with every later request, and an endpoint that refuses the field
    then fails every turn of that session.
    """
    by_name: dict[str, list[LLMModelRecord]] = {}
    for row in rows:
        name = row.model.strip()
        if name:
            by_name.setdefault(name, []).append(row)
    models: list[OpenClawProviderModel] = []
    for name, group in by_name.items():
        max_tokens = max(getattr(row, "max_output_tokens", None) or 0 for row in group)
        vision = any(getattr(row, "supports_vision", False) for row in group)
        efforts = [
            effort
            for row in group
            if (effort := normalize_reasoning_effort(getattr(row, "reasoning_effort", None))) is not None
        ]
        above_none = any(effort != "none" for effort in efforts)
        if api is None and not (max_tokens > 0 or vision or above_none):
            continue
        compat = guest_model_compat(provider) if efforts else None
        reasoning = above_none or (bool(efforts) and guest_off_needs_reasoning(provider))
        model: OpenClawProviderModel = {"id": name, "name": name}
        if max_tokens > 0:
            model["maxTokens"] = max_tokens
        if vision:
            model["input"] = ["text", "image"]
        if reasoning:
            model["reasoning"] = True
        elif api == "openai-completions":
            model["reasoning"] = False
        if compat is not None:
            model["compat"] = compat
        models.append(model)
    return tuple(models)
