"""Pool rows as OpenClaw provider ids, env names and ``models.providers`` entries."""

import re
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass

from app.core.json_types import JsonObject, json_object_from
from app.records.llm import LLMModelRecord
from app.services.llm.registry import get_provider_spec
from app.services.service_contracts import OpenClawProviderApi, OpenClawProviderEntry, OpenClawProviderModel

__all__ = [
    "GuestEndpoint",
    "GuestEndpoints",
    "guest_provider_env_key",
    "guest_provider_id",
    "resolve_guest_endpoints",
]

_XAI_GUEST_PROVIDERS = frozenset({"grok", "xai", "x-ai", "x_ai"})
# Their OpenClaw plugin speaks another wire protocol than the engine's client (anthropic, gemini, minimax), needs a URL
# shape the pool row does not carry (ollama's native URL has no /v1) or authenticates differently (azure).
_NO_ENTRY_PROVIDERS = frozenset({"anthropic", "gemini", "ollama", "azure", "minimax"})
# OpenAI-compatible ids both guest images bundle: a baseUrl alone redirects them and they keep their own api.
_BUNDLED_OPENAI_COMPATIBLE = frozenset({"openai", "xai", "openrouter", "vllm", "sglang"})
_API_BY_PROTOCOL: Mapping[str, OpenClawProviderApi] = {
    "openai_compatible": "openai-completions",
    "openai_responses": "openai-responses",
}
_ENV_REFERENCE_NAME = re.compile(r"[A-Z][A-Z0-9_]*")


def guest_provider_id(provider: str) -> str:
    """OpenClaw bundled plugin id. Grok/xAI pool rows map to ``xai``."""
    normalized = (provider or "").strip().lower()
    if normalized in _XAI_GUEST_PROVIDERS:
        return "xai"
    return normalized


def guest_provider_env_key(provider: str) -> str:
    """Env var the guest plugin reads for this pool provider; a hyphen cannot be named in a ``${VAR}`` reference."""
    if guest_provider_id(provider) == "xai":
        return "XAI_API_KEY"
    name = (provider or "").strip()
    return f"{name.upper().replace('-', '_')}_API_KEY" if name else ""


@dataclass(frozen=True, slots=True)
class GuestEndpoint:
    """One guest provider id whose pool row points somewhere other than the OpenClaw default.

    ``keyed`` is true when the owning row's own key is the one the guest receives under ``env_key``.
    """

    provider_id: str
    base_url: str
    api: OpenClawProviderApi | None
    env_key: str
    keyed: bool
    models: tuple[OpenClawProviderModel, ...]

    def entry(self, env: Mapping[str, object], *, canonical: bool = False) -> OpenClawProviderEntry:
        entry: OpenClawProviderEntry = {"baseUrl": self.base_url}
        if self.api is None:
            return entry
        entry["api"] = self.api
        if self.keyed and self.env_key in env and _ENV_REFERENCE_NAME.fullmatch(self.env_key):
            entry["apiKey"] = "${" + self.env_key + "}"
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
    overridden endpoint of the same id, so those ids keep the OpenClaw default endpoint and are reported as withheld.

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
    if spec is None or spec.provider in _NO_ENTRY_PROVIDERS or spec.protocol not in _API_BY_PROTOCOL:
        return None
    configured = _normalize_url(owner.base_url)
    if provider_id in _BUNDLED_OPENAI_COMPATIBLE:
        if not configured or configured == _normalize_url(spec.default_base_url):
            return None
        return GuestEndpoint(provider_id, configured, None, "", False, ())
    base_url = _effective_base_url(owner)
    if not base_url:
        return None
    return GuestEndpoint(
        provider_id,
        base_url,
        _API_BY_PROTOCOL[spec.protocol],
        guest_provider_env_key(owner.provider),
        keyed,
        _models(rows),
    )


def _models(rows: list[LLMModelRecord]) -> tuple[OpenClawProviderModel, ...]:
    models: dict[str, OpenClawProviderModel] = {}
    for row in rows:
        name = row.model.strip()
        if not name or name in models:
            continue
        model: OpenClawProviderModel = {"id": name, "name": name}
        if row.max_output_tokens is not None and row.max_output_tokens > 0:
            model["maxTokens"] = row.max_output_tokens
        if row.supports_vision:
            model["input"] = ["text", "image"]
        if row.reasoning_effort not in (None, "", "none"):
            model["reasoning"] = True
        models[name] = model
    return tuple(models.values())
