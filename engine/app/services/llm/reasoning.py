"""Canonical reasoning-effort mapping for provider-native request fields.

Org admins pick one of ``none`` / ``low`` / ``medium`` / ``high`` / ``xhigh`` / ``max`` / ``ultra``.
Each provider gets a different request shape (and some clamp levels they do
not expose). This module is the only place those translations live.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Literal

from app.core.json_types import JsonObject, is_str_dict
from app.services.llm.registry import normalize_provider
from app.services.service_contracts import OpenClawModelCompat

ReasoningEffort = Literal["none", "low", "medium", "high", "xhigh", "max", "ultra"]

CANONICAL_REASONING_EFFORTS: tuple[ReasoningEffort, ...] = ("none", "low", "medium", "high", "xhigh", "max", "ultra")

# What the Models UI may offer. Values missing from a provider are still
# accepted and clamped in ``native_reasoning_effort``.
_PROVIDER_EFFORTS: dict[str, tuple[ReasoningEffort, ...]] = {
    "openai": CANONICAL_REASONING_EFFORTS,
    "openai-response": CANONICAL_REASONING_EFFORTS,
    "azure": CANONICAL_REASONING_EFFORTS,
    "grok": ("none", "low", "medium", "high", "xhigh"),
    "openrouter": CANONICAL_REASONING_EFFORTS,
    "anthropic": CANONICAL_REASONING_EFFORTS,
    "gemini": ("none", "low", "medium", "high"),
    "deepseek": CANONICAL_REASONING_EFFORTS,
    "qwen": ("none", "low", "medium", "high", "xhigh"),
}

# Native value sent on the wire after clamping.
_NATIVE_EFFORT: dict[str, dict[ReasoningEffort, str]] = {
    "gemini": {
        "none": "minimal",
        "low": "low",
        "medium": "medium",
        "high": "high",
        "xhigh": "high",
        "max": "high",
        "ultra": "high",
    },
    "deepseek": {
        "none": "none",
        "low": "low",
        "medium": "high",
        "high": "high",
        "xhigh": "max",
        "max": "max",
        "ultra": "max",
    },
    "qwen": {
        "none": "none",
        "low": "low",
        "medium": "medium",
        "high": "xhigh",
        "xhigh": "xhigh",
        "max": "xhigh",
        "ultra": "xhigh",
    },
    "grok": {
        "none": "low",
        "low": "low",
        "medium": "medium",
        "high": "high",
        "xhigh": "xhigh",
        "max": "xhigh",
        "ultra": "xhigh",
    },
}


def normalize_reasoning_effort(value: object) -> ReasoningEffort | None:
    """Return a canonical effort, or None when unset / unknown."""
    if value is None:
        return None
    text = str(value).strip().lower()
    for effort in CANONICAL_REASONING_EFFORTS:
        if text == effort:
            return effort
    return None


def guest_thinking_level(effort: object) -> str | None:
    """The OpenClaw thinking level for ``effort``, or None when it is unset / unknown.

    OpenClaw names the same ladder and calls ``none`` ``off``. The effort is not clamped here: a guest clamps an
    inherited default per run by the selected model's own provider profile.
    """
    normalized = normalize_reasoning_effort(effort)
    if normalized is None:
        return None
    return "off" if normalized == "none" else normalized


# What a guest needs on a model of these providers to send the whole effort ladder: a custom model otherwise offers
# off to high only, and OpenClaw clamps a level it does not list. Written only where the provider's wire accepts it.
_GUEST_COMPAT: dict[str, OpenClawModelCompat] = {
    "deepseek": {"supportedReasoningEfforts": ["low", "medium", "high", "xhigh", "max"]},
    "qwen": {"thinkingFormat": "qwen"},
    "openai-response": {
        "supportsReasoningEffort": True,
        "supportedReasoningEfforts": ["none", "low", "medium", "high", "xhigh", "max"],
        "reasoningEffortMap": {"off": "none"},
    },
}


def guest_model_compat(provider: str) -> OpenClawModelCompat | None:
    """The ``compat`` block of a guest model of ``provider`` whose row sets an effort, or None when it needs none."""
    compat = _GUEST_COMPAT.get(normalize_provider(provider))
    return deepcopy(compat) if compat is not None else None


# Where OpenClaw sends the off signal only for a model that declares ``reasoning: true``: the providers with a compat
# block above and openrouter, which takes the signal on any model but never gets a compat (OpenClaw keeps the
# catalog's own only for a model that declares none). Anywhere else a declared ``none`` would make it send an effort
# of ``none``, which the API rejects.
_GUEST_OFF_NEEDS_REASONING = frozenset({*_GUEST_COMPAT, "openrouter"})


def guest_off_needs_reasoning(provider: str) -> bool:
    """Whether a guest model of ``provider`` whose row sets an effort, ``none`` included, must declare reasoning."""
    return normalize_provider(provider) in _GUEST_OFF_NEEDS_REASONING


def supported_reasoning_efforts(provider: str) -> tuple[str, ...]:
    """Efforts the admin UI should offer for ``provider``."""
    return _PROVIDER_EFFORTS.get(normalize_provider(provider), ())


def native_reasoning_effort(provider: str, effort: ReasoningEffort) -> str:
    """Map a canonical effort onto the provider's native enum value."""
    key = normalize_provider(provider)
    table = _NATIVE_EFFORT.get(key)
    if table is not None and table:
        return table[effort]
    return "max" if effort == "ultra" else effort


def reasoning_effort_fields(provider: str, effort: object) -> JsonObject:
    """Return extra request fields for ``provider`` at ``effort``.

    Empty when the provider has no effort control or ``effort`` is unset.
    """
    normalized = normalize_reasoning_effort(effort)
    if normalized is None:
        return {}
    key = normalize_provider(provider)
    if key not in _PROVIDER_EFFORTS:
        return {}
    native = native_reasoning_effort(key, normalized)

    if key == "anthropic":
        if normalized == "none":
            return {"thinking": {"type": "disabled"}, "output_config": {"effort": "low"}}
        return {"output_config": {"effort": native}}
    if key == "openai-response":
        return {"reasoning": {"effort": native}}
    if key == "gemini":
        return {"generationConfig": {"thinkingConfig": {"thinkingLevel": native}}}
    if key == "deepseek":
        if normalized == "none":
            return {"thinking": {"type": "disabled"}}
        return {"reasoning_effort": native, "thinking": {"type": "enabled"}}
    if key == "qwen":
        if normalized == "none":
            return {"enable_thinking": False}
        return {"reasoning_effort": native, "enable_thinking": True}
    if key == "openrouter":
        # OpenRouter answers 400 when `reasoning_effort` and `reasoning.effort` both arrive; the nested object is its
        # documented form and takes `none`.
        return {"reasoning": {"effort": native}}
    # OpenAI chat, Azure, Grok: top-level reasoning_effort.
    return {"reasoning_effort": native}


def apply_reasoning_effort(
    payload: dict[str, object],
    *,
    provider: str,
    effort: object,
) -> dict[str, object]:
    """Merge typed effort fields in place, preserving arbitrary provider options."""
    extra = reasoning_effort_fields(provider, effort)
    if not extra:
        return payload
    _deep_merge(payload, extra)
    return payload


def _deep_merge(target: dict[str, object], extra: JsonObject) -> None:
    for key, value in extra.items():
        existing = target.get(key)
        if is_str_dict(existing) and isinstance(value, dict):
            _deep_merge(existing, value)
        else:
            target[key] = value
