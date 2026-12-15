import pytest
from scripts.db_pool_budget import main


@pytest.mark.parametrize(
    ("surge", "pool_total", "combined", "status"),
    [("0", 102, 120, 0), ("1", 136, 154, 1)],
)
def test_default_pools_fit_exactly_before_surge(
    capsys: pytest.CaptureFixture[str], surge: str, pool_total: int, combined: int, status: int
) -> None:
    exit_code = main(["--max-connections", "120", "--headroom", "18", "--group", f"all:3:1:{surge}:30:4"])

    assert exit_code == status
    stdout = capsys.readouterr().out
    assert f"Pool demand: {pool_total} / 102 available" in stdout
    assert f"With headroom: {combined} / 120 max_connections" in stdout


def test_sums_groups_and_counts_surge_in_processes_not_replicas(capsys: pytest.CaptureFixture[str]) -> None:
    exit_code = main(
        [
            "--max-connections",
            "100",
            "--headroom",
            "5",
            "--group",
            "api:2:3:1:7:3",
            "--group",
            "worker:2:1:0:5:4",
        ]
    )

    assert exit_code == 0
    stdout = capsys.readouterr().out
    assert "api: 7 processes x (7 main + 3 durable) = 70 connections" in stdout
    assert "worker: 2 processes x (5 main + 4 durable) = 18 connections" in stdout
    assert "Pool demand: 88 / 95 available" in stdout


@pytest.mark.parametrize(
    ("maximum", "headroom", "groups"),
    [
        ("many", "5", ("api:1:1:0:30:4",)),
        ("0", "0", ("api:1:1:0:30:4",)),
        ("100", "-1", ("api:1:1:0:30:4",)),
        ("100", "101", ("api:1:1:0:30:4",)),
        ("100", "0", ()),
        ("100", "0", ("api:1:1:30:4",)),
        ("100", "0", (":1:1:0:30:4",)),
        ("100", "0", ("api:1:two:0:30:4",)),
        ("100", "0", ("api:-1:1:0:30:4",)),
        ("100", "0", ("api:1:0:0:30:4",)),
        ("100", "0", ("api:1:1:-1:30:4",)),
        ("100", "0", ("api:1:1:0:0:4",)),
        ("100", "0", ("api:1:1:0:30:0",)),
    ],
)
def test_invalid_input_is_a_usage_error_not_a_budget(
    capsys: pytest.CaptureFixture[str], maximum: str, headroom: str, groups: tuple[str, ...]
) -> None:
    group_args = [value for group in groups for value in ("--group", group)]

    with pytest.raises(SystemExit) as raised:
        _ = main(["--max-connections", maximum, "--headroom", headroom, *group_args])

    assert raised.value.code == 2
    captured = capsys.readouterr()
    assert "error:" in captured.err
    assert not captured.out
