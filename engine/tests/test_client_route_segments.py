from pathlib import Path

import pytest

from app.main import app
from route_dispatch import effective_routes
from test_client_route_resolution import PLACEHOLDER, ExtractionError, client_failures, extract_calls

WRAPPER = """
function requestLifecycle(target: AgentTarget, action: string, body: object = {}) {
  return apiRequest(`/api/agents/${target.agentId}/${action}`, {method: 'POST', body});
}
"""


@pytest.mark.parametrize(
    ("argument", "endpoints"),
    [
        ("'start'", ("start",)),
        ('"start"', ("start",)),
        ("`start`", ("start",)),
        ("enabled ? 'start' : `stop`", ("start", "stop")),
    ],
)
def test_resolves_finite_forwarded_segments(argument: str, endpoints: tuple[str, ...]) -> None:
    source = WRAPPER + f"function start() {{ return requestLifecycle(target, {argument}, {{x: 1}}); }}"
    source += "function startNewContainer() { return requestLifecycle(target, 'start-new-container'); }"
    calls = extract_calls(source, "client.ts")
    assert [(call.method, call.path, call.file, call.line, call.function) for call in calls] == [
        ("POST", f"/api/agents/{PLACEHOLDER}/{endpoint}", "client.ts", 3, "requestLifecycle")
        for endpoint in (*endpoints, "start-new-container")
    ]


def test_resolves_google_workspace_client_requests() -> None:
    root = Path(__file__).resolve().parents[2]
    file = "web-e/src/lib/gogcli-api.ts"
    calls = extract_calls((root / file).read_text(), file)
    prefix = f"/api/agents/{PLACEHOLDER}/gogcli"
    assert [(call.method, call.path) for call in calls] == [
        ("POST", f"{prefix}/keyring-secret"),
        ("POST", f"{prefix}/auth/start"),
        ("GET", f"{prefix}/auth/status"),
    ]
    assert client_failures(calls, effective_routes(app), redirect_slashes=app.router.redirect_slashes) == []


def test_reports_unknown_concrete_forwarded_endpoint() -> None:
    source = WRAPPER + "requestLifecycle(target, 'start'); requestLifecycle(target, 'unsupported-action');"
    failures = client_failures(
        extract_calls(source, "client.ts"), effective_routes(app), redirect_slashes=app.router.redirect_slashes
    )
    assert failures == [f"POST /api/agents/{PLACEHOLDER}/unsupported-action (client.ts:3): no route matches"]


@pytest.mark.parametrize(
    "extra",
    [
        "",
        "requestLifecycle(target, action);",
        "requestLifecycle(target, `start-${dynamic}`);",
        "requestLifecycle(lease);",
        "requestLifecycle(...args, 'start');",
        "requestLifecycle(target, enabled ? 'start' : dynamic);",
        "requestLifecycle(target, 'start'); requestLifecycle(target, dynamic);",
        "const alias = requestLifecycle; alias(target, 'start');",
        "requestLifecycle.call(null, lease, 'start');",
        "requestLifecycle(target, '../start');",
        "requestLifecycle(target, 'start?query=1');",
        r"requestLifecycle(target, '\x73tart');",
        r"requestLifecycle(target, '\u0073tart');",
        "requestLifecycle = other; requestLifecycle(target, 'start');",
        "function shadow(requestLifecycle) { requestLifecycle(target, 'start'); }",
        "`${requestLifecycle(target, 'start')}`;",
    ],
)
def test_rejects_unresolved_forwarded_segments(extra: str) -> None:
    source = WRAPPER + extra
    with pytest.raises(ExtractionError, match="route segment") as error:
        extract_calls(source, "client.ts")
    assert "client.ts:3:" in str(error.value)


@pytest.mark.parametrize(
    "change",
    [
        "action = 'not-mounted';",
        "action ||= 'not-mounted';",
        "{ const action = 'not-mounted'; }",
        "function nested(action) {}",
        "`${action = 'not-mounted'}`;",
        "`${`${action = 'not-mounted'}`}`;",
        "arguments[1] = 'not-mounted';",
        "eval('action = unknown');",
    ],
)
def test_rejects_mutated_or_shadowed_segment_parameter(change: str) -> None:
    source = WRAPPER.replace("  return apiRequest", f"  {change}\n  return apiRequest")
    source += "requestLifecycle(target, 'start');"
    with pytest.raises(ExtractionError, match="route segment"):
        extract_calls(source)


@pytest.mark.parametrize(
    "source",
    [
        "export " + WRAPPER.lstrip() + "requestLifecycle(target, 'start');",
        WRAPPER.replace("action: string", "action: string = 'start'") + "requestLifecycle(lease);",
        WRAPPER.replace("body: object = {}", "body = (action = 'not-mounted')") + "requestLifecycle(target, 'start');",
        WRAPPER.replace("body: object = {}", "body = `${action = 'not-mounted'}`")
        + "requestLifecycle(target, 'start');",
        WRAPPER.replace("action: string", "{action}: Options") + "requestLifecycle(target, {action: 'start'});",
        "function load(action: string) { return apiRequest(`/api/agents/${agentId}/${action}`); }",
        "apiRequest(`/api/agents/${agentId}/${operation}`);",
    ],
)
def test_rejects_open_ended_segment_bindings(source: str) -> None:
    with pytest.raises(ExtractionError, match="route segment"):
        extract_calls(source)


@pytest.mark.parametrize("expression", ["'start'", "`start`", "enabled ? 'start' : 'start-new-container'"])
def test_resolves_finite_inline_segment_literals(expression: str) -> None:
    source = f"apiRequest(`/api/agents/${{agentId}}/${{{expression}}}`, {{method: 'POST'}});"
    calls = extract_calls(source)
    endpoints = ("start", "start-new-container") if expression.startswith("enabled") else ("start",)
    assert [(call.method, call.path) for call in calls] == [
        ("POST", f"/api/agents/{PLACEHOLDER}/{endpoint}") for endpoint in endpoints
    ]


def test_resolves_forwarded_first_parameter() -> None:
    source = """
    function dispatch(action: string, agentId: string) {
      return apiRequest(`/api/agents/${agentId}/${action}`, {method: 'POST'});
    }
    dispatch('start', agentId);
    """
    calls = extract_calls(source)
    assert [(call.method, call.path) for call in calls] == [("POST", f"/api/agents/{PLACEHOLDER}/start")]
