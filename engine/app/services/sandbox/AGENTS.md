# app/services/sandbox

This package is security-sensitive. Keep top-level files limited to public contracts, config, and registry.

## Layout

- Python modules at top level are `base.py`, `config.py`, `registry.py`, and `__init__.py`. Backend subdirectories are `api/`, `local/`, and `remote/`; `AGENTS.md` also lives here.
- Local implementations belong in `local/`; read `local/AGENTS.md` before changing isolation behavior.
- API/cloud implementations belong in `api/`; read `api/AGENTS.md` before changing SDK/API backends.
- Remote/self-hosted implementations belong in `remote/`; read `remote/AGENTS.md` before changing endpoint-driven backends.
- Do not add concrete backend implementations directly under `app/services/sandbox/`.

## Supported Types

Supported `SANDBOX_TYPE` values are source-defined in `config.py`: `subprocess`, `docker`, `e2b`, `judge0`, `codesandbox`, `self_hosted`, and `aio_sandbox`.

The enum member for `codesandbox` is misspelled as `CODEDANDBOX` while its value is correct. Preserve that name unless performing an explicit compatibility migration.

## Registry

- New built-in backends must be added to `SandboxType` and `_register_builtin_backends()` in `registry.py`.
- Optional cloud SDKs may be lazy imports. Missing SDKs should be runtime configuration errors, not top-level import failures.
- API and remote backends must keep network calls async, bounded by configured timeouts, and isolated under `api/` or `remote/` rather than the top-level package.

## Caller Contracts

- Callers should use `get_sandbox_backend()` from `registry.py`; do not instantiate concrete backends from route or tool code.
- `SandboxConfig` is the shared config object. Platform defaults come from `app.config.get_sandbox_config()`; per-agent overrides use `SandboxConfig.from_dict(...)`.
- Keep env/default parsing in `app/config.py` / `SandboxConfig`, not inside individual backends.
- `memory_limit` (platform `SANDBOX_MEMORY_LIMIT`, default `256m`) for the `subprocess` and `docker` types is validated when `SandboxConfig` is built: `parse_memory_limit` accepts ASCII digits with an optional case-insensitive `k`, `m` or `g` suffix (binary multiples; no suffix is bytes), from 6 MiB (Docker's floor) to 2**63 - 1 bytes, and `memory_limit_bytes` returns the size. Other types forward the raw value in their own units. An invalid platform or per-agent value is a `ValueError` that `execute_code` reports as `Sandbox configuration error`.
- Concurrency is capped at the caller, not in a backend: `agent_tool_exec/code_exec.py` holds `SANDBOX_MAX_CONCURRENT_EXECUTIONS` process-wide slots (default 8, all agents and backends) and waits up to `SANDBOX_EXECUTION_QUEUE_WAIT_SECONDS` for one (default 10, `0` refuses at once). `get_sandbox_backend` builds a new backend per call, so a backend cannot hold the count.
- Every backend must return `ExecutionResult` and `SandboxCapabilities` shapes from `base.py`.
- `SandboxCapabilities.uses_work_dir` says that the backend reads or writes the directory passed as `work_dir`. Only `subprocess` does; the other six declare `False` and are called with `work_dir=None`. The default is `True`, so a new backend that forgets the field gets the copy; declare `False` only for a backend that never reads `work_dir`. `agent_tool_exec/code_exec.py` reads the field from the backend it is about to run and copies the agent's files only when it is `True`. `filesystem_available` is a different statement: `docker` reports `True` for the container's own file system.
- Backend selection and fallback policy belong in the registry/caller boundary, not inside API or remote backends.
- Dangerous-pattern filters live in `local/subprocess_backend.py`. `agent_tools.py` re-exports the `_execute_code` entry point.
- Local and E2B code tools execute only through the configured sandbox backend. Configuration or execution errors surface without retrying on the host.
- Code-exec tool path: `app/services/agent_tool_exec/code_exec.py` merges DB tool config over platform `get_sandbox_config()`.
- Tests should fake backend clients rather than require live cloud services, Docker daemons, or host isolation binaries.

## Proxy And Network Policy

- Guest proxy fields: `http_proxy`, `https_proxy`, `no_proxy` on `SandboxConfig` / `SandboxConfigOverrides`.
- Platform env: `SANDBOX_HTTP_PROXY`, `SANDBOX_HTTPS_PROXY`, `SANDBOX_NO_PROXY` only - never inherit global `HTTP_PROXY` / process env into sandboxes.
- Use `SandboxConfig.resolve_proxy_env()` as the single injection helper. It returns `{}` when `allow_network` is false.
- Local backends inject via process/container env; do not put proxy secrets on bwrap argv. See `local/AGENTS.md`.
- Changing `allow_network` or proxy keys in agent tool config is platform/org admin only (`app/api/tools.py`).

## Endpoint Binding And Private-Network Authority

- An API key is bound to the endpoint it was issued for. `SandboxConfig.from_dict(config, fallback, provenance=...)` keeps `api_key` only when the `api_url` visible at the writing layer has the same origin as the resolved `api_url` (`_bound_api_key`). Otherwise it logs a warning and drops the key; it never substitutes the platform key for an endpoint override.
- Private-network authority is server-established. `SandboxConfig.operator_url` is a `PrivateAttr` set only by `grant_operator_endpoint()`, so JSON, `model_validate` and dumps cannot create or reveal it. `app.config.get_sandbox_config()` grants it for the platform endpoint; `from_dict` grants it only when `api_url` and `sandbox_type` were written by the built-in global layer, or by the platform default whose operator origin matches. Tenant, agent, untrusted layers and a plain mapping without `ConfigProvenance` never gain it. Provenance rules: `../tool_runtime/AGENTS.md`.
- Every backend that calls a configurable endpoint (`judge0`, `self_hosted`, `aio_sandbox`) must get its client from `SandboxConfig.http_client(base_url=..., timeout=...)`: the operator origin receives `operator_http_client`; everything else `public_http_client` (public addresses only, origin-bound, no redirects, no environment proxies). Do not open a raw `httpx.AsyncClient` against a configured URL, and return `ENDPOINT_BLOCKED_MESSAGE` for `OutboundPolicyError`.
