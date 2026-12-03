"""Docker CLI telemetry of the agent manager's shared pywhales client: counting, the rendered series and the wiring."""

import sys
from functools import partial
from itertools import product

import httpx
import pytest
from fastapi import FastAPI
from pywhales import DockerClient
from pywhales.telemetry import (
    AdmissionDecisionRecord,
    AdmissionId,
    CompletionRecord,
    LaunchRecord,
    OperationFamily,
    Outcome,
    RefusalOutcome,
    RefusalRecord,
)

from app.api.metrics import build_metrics_router
from app.core import metrics
from app.services import agent_manager as agent_manager_module, docker_cli_telemetry
from app.services.agent_manager import AgentManager
from app.services.docker_cli_telemetry import Counters

TOKEN = "docker-cli-telemetry-token"
FAMILIES: tuple[OperationFamily, ...] = ("captured", "stream", "archive_load", "archive_save")
OUTCOMES: tuple[Outcome, ...] = ("success", "failure", "timeout", "closed", "cancelled", "limit")
REFUSAL_OUTCOMES: tuple[RefusalOutcome, ...] = ("cancelled", "timeout", "limit")


@pytest.fixture
def counters(monkeypatch: pytest.MonkeyPatch) -> Counters:
    # Other tests make real pywhales calls through the shared client, so no test reads the process-wide counters.
    fresh = Counters()
    monkeypatch.setattr(docker_cli_telemetry, "_counters", fresh)
    return fresh


def _completion(family: OperationFamily, outcome: Outcome, seconds: float = 0.0) -> CompletionRecord:
    return CompletionRecord(family, outcome, seconds, attempt_id="attempt")


def _refusal(family: OperationFamily, outcome: RefusalOutcome) -> RefusalRecord:
    return RefusalRecord(family, outcome, attempt_id="attempt")


def _completions(family: str, outcome: str) -> str:
    return f'maraclaw_docker_cli_completions_total{{family="{family}",outcome="{outcome}"}}'


def _refusals(family: str, outcome: str) -> str:
    return f'maraclaw_docker_cli_refusals_total{{family="{family}",outcome="{outcome}"}}'


def _seconds(family: str) -> str:
    return f'maraclaw_docker_cli_seconds_total{{family="{family}"}}'


def _series() -> dict[str, float]:
    return {
        name: float(value)
        for line in metrics.render(docker_cli_telemetry.metric_families()).splitlines()
        if not line.startswith("#")
        for name, value in (line.rsplit(" ", 1),)
    }


def _sum(series: dict[str, float], prefix: str) -> float:
    return sum(value for name, value in series.items() if name.startswith(prefix))


@pytest.mark.usefixtures("counters")
def test_a_completion_counts_under_its_family_and_outcome_and_adds_its_seconds() -> None:
    for record in (
        _completion("captured", "success", 0.25),
        _completion("captured", "success", 0.5),
        _completion("captured", "timeout", 2.0),
        _completion("stream", "closed", 1.5),
    ):
        docker_cli_telemetry.observe(record)

    series = _series()
    assert series[_completions("captured", "success")] == 2
    assert series[_completions("captured", "timeout")] == 1
    assert series[_completions("stream", "closed")] == 1
    assert _sum(series, "maraclaw_docker_cli_completions_total") == 4
    assert series[_seconds("captured")] == pytest.approx(2.75)
    assert series[_seconds("stream")] == pytest.approx(1.5)
    assert series[_seconds("archive_load")] == 0
    assert series[_seconds("archive_save")] == 0
    assert _sum(series, "maraclaw_docker_cli_refusals_total") == 0


@pytest.mark.usefixtures("counters")
def test_a_refusal_counts_under_its_family_and_outcome_and_is_neither_a_completion_nor_seconds() -> None:
    for record in (
        _refusal("captured", "limit"),
        _refusal("captured", "limit"),
        _refusal("stream", "cancelled"),
        _refusal("archive_save", "timeout"),
    ):
        docker_cli_telemetry.observe(record)

    series = _series()
    assert series[_refusals("captured", "limit")] == 2
    assert series[_refusals("stream", "cancelled")] == 1
    assert series[_refusals("archive_save", "timeout")] == 1
    assert _sum(series, "maraclaw_docker_cli_refusals_total") == 4
    assert _sum(series, "maraclaw_docker_cli_completions_total") == 0
    assert _sum(series, "maraclaw_docker_cli_seconds_total") == 0


@pytest.mark.usefixtures("counters")
def test_launches_and_admission_decisions_are_ignored() -> None:
    before = _series()

    docker_cli_telemetry.observe(LaunchRecord("captured", attempt_id="attempt"))
    docker_cli_telemetry.observe(AdmissionDecisionRecord(AdmissionId("admission"), "granted", 0.5))

    assert _series() == before
    assert not any(before.values())


@pytest.mark.usefixtures("counters")
def test_fresh_counters_render_every_series_at_zero() -> None:
    families = docker_cli_telemetry.metric_families()

    assert [(family.name, family.kind, len(family.samples)) for family in families] == [
        ("maraclaw_docker_cli_completions_total", "counter", 24),
        ("maraclaw_docker_cli_refusals_total", "counter", 12),
        ("maraclaw_docker_cli_seconds_total", "counter", 4),
    ]
    series = _series()
    assert set(series) == {
        *(_completions(family, outcome) for family, outcome in product(FAMILIES, OUTCOMES)),
        *(_refusals(family, outcome) for family, outcome in product(FAMILIES, REFUSAL_OUTCOMES)),
        *(_seconds(family) for family in FAMILIES),
    }
    assert not any(series.values())


@pytest.mark.usefixtures("counters")
async def test_the_scrape_route_serves_the_current_counters() -> None:
    docker_cli_telemetry.observe(_completion("captured", "failure", 0.5))
    app = FastAPI()
    app.include_router(build_metrics_router(TOKEN))

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/metrics", headers={"Authorization": f"Bearer {TOKEN}"})

    assert response.status_code == 200
    assert {
        "# TYPE maraclaw_docker_cli_completions_total counter",
        "# TYPE maraclaw_docker_cli_refusals_total counter",
        "# TYPE maraclaw_docker_cli_seconds_total counter",
        f"{_completions('captured', 'failure')} 1",
        f"{_seconds('captured')} 0.5",
        f"{_refusals('archive_save', 'limit')} 0",
    } <= set(response.text.splitlines())


@pytest.mark.usefixtures("counters")
def test_the_agent_managers_client_reports_the_commands_it_launches(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given the manager's own client constructor, pointed at a CLI that lists no containers.
    monkeypatch.setattr(
        agent_manager_module, "DockerClient", partial(DockerClient, client_call=[sys.executable, "-c", "pass"])
    )
    client = AgentManager._connect_docker()
    assert client is not None

    # When it lists containers.
    assert client.container.list() == []

    # Then the one captured command is counted as a success with a measured duration.
    series = _series()
    assert series[_completions("captured", "success")] == 1
    assert _sum(series, "maraclaw_docker_cli_completions_total") == 1
    assert series[_seconds("captured")] > 0
