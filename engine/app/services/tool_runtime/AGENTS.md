# app/services/tool_runtime

Runtime **visibility and config**, not execution.

## Where

| File | Role |
|---|---|
| `catalog.py` | DB-backed `get_agent_tools_for_llm` (one connection when the pool is up; disabled-core, Feishu gate, `okr_agent_only`, `oneshot_only`) |
| `tool_config.py` | Per-agent config, decrypt, 60s cache |
| `provenance.py` | `ConfigLayer`, `FieldSource`, `ConfigProvenance`, `ProvenancedConfig`, `merge_layers`, `config_provenance` |

Execution belongs in `agent_tool_exec/` (`@register`). Seed tables belong in `tool_definitions/`. OpenAI catalog slices come from `agent_tools_definitions/`. Do not add handlers here.

## Config provenance

- `get_tool_config` merges layers through `merge_layers` in order: global (`builtin_global` for builtin tools, otherwise `custom_global`), tenant (builtin tools only), agent. Later layers win per field.
- The result is a `ProvenancedConfig` (a `dict` subclass) whose `.provenance` records, for every field, the layer that wrote the winning value and the `api_url` visible at that layer. Provenance rides on the object out-of-band, never as stored JSON keys, because stored JSON is untrusted. The cached object keeps it.
- Any copy (`dict(config)`, `{**config}`) is a plain mapping: `config_provenance()` returns `None` and consumers must read it conservatively. `SandboxConfig.from_dict` then treats every value as `untrusted`, grants no private-network authority and binds an `api_key` to the mapping's own `api_url`. Do not rebuild or filter a loader result before handing it to a consumer that needs provenance.
- Sensitive fields of every layer are read with `header_safe_key` (`../../core/AGENTS.md`, Security), so a handler gets a key that fits into a request header; the other fields keep every character.
- A decryption failure raises `ToolConfigDecryptionError` with no detail and never falls back to another layer. Consumer rules: `../sandbox/AGENTS.md`. Tests: `tests/test_sandbox_tool_config_provenance.py`, `tests/test_sandbox_config_binding.py`, `tests/test_tool_runtime_tool_config.py`.

Facade wiring (`CatalogDependencies`) still lives on `agent_tools.py` - keep new logic out of that file.

A DB row whose seed `config.oneshot_only` is truthy is skipped unless the caller names it in `include_oneshot_only` (the facade forwards it; only `heartbeat._offered_tools` passes it, with the one-shot task's `tool_names`, so chat, heartbeat and trigger runs never see such a tool). Naming lifts that gate and nothing else: an explicitly disabled assignment, a non-default tool without an assignment and a `feishu` tool without Feishu stay out. The gate reads DB rows only: a static always-on tool of the same name is still appended after the loop, so never give a `oneshot_only` row a core tool's name.
