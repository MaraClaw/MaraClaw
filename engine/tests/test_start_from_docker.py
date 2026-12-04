import re
import subprocess
from ipaddress import IPv4Address, IPv4Network
from itertools import combinations
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from app.config import SHUTDOWN_KILL_MARGIN_SECONDS, Settings

SCRIPT = Path(__file__).resolve().parents[1] / "start-from-docker.sh"
ENTRYPOINT = Path(__file__).resolve().parents[1] / "entrypoint.sh"
DOCKERFILE = Path(__file__).resolve().parents[1] / "Dockerfile"
DEFAULT_STOP_TIMEOUT = str(
    Settings.model_fields["SHUTDOWN_HTTP_GRACE_SECONDS"].default
    + Settings.model_fields["SHUTDOWN_CLEANUP_BUDGET_SECONDS"].default
    + SHUTDOWN_KILL_MARGIN_SECONDS
)


LAUNCHERS = {
    "engine": SCRIPT,
    "web-e": SCRIPT.parents[1] / "web-e" / SCRIPT.name,
    "web-a": SCRIPT.parents[1] / "web-a" / SCRIPT.name,
}


def _launcher_with(tmp_path: Path, fake_docker: str, source: Path = SCRIPT) -> Path:
    directory = tmp_path / "engine checkout"
    directory.mkdir()
    script = directory / source.name
    script.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
    bin_dir = directory / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(fake_docker, encoding="utf-8")
    docker.chmod(0o755)
    return script


@pytest.fixture
def launcher(tmp_path: Path) -> Path:
    return _launcher_with(
        tmp_path,
        "#!/bin/bash\n"
        "set -eu\n"
        '[ "$1" = build ] || exit 99\n'
        'printf "%s\\0" "$@" > "$QA_OUTPUT/args"\n'
        'printf "%s\\0" "${QA_VALUE-unset}" "${CORS_ORIGINS-unset}" "${QA_EMPTY-unset}" '
        '> "$QA_OUTPUT/values"\n',
    )


RECORDING_DOCKER = (
    "#!/bin/bash\n"
    "set -eu\n"
    'printf \'%s\\x1f\' "$@" >> "$QA_OUTPUT/calls"\n'
    "printf '\\n' >> \"$QA_OUTPUT/calls\"\n"
    'case "$1" in\n'
    '    create) for image; do :; done; printf "%s" "$image" > "$QA_OUTPUT/created" ;;\n'
    '    cp) cp "$QA_OUTPUT/created" "$3" ;;\n'
    '    info) [ -z "${QA_INFO_FAILS-}" ] || exit 1; printf "%s\\n" "${QA_LOG_DRIVER-}" ;;\n'
    '    version) printf "%s\\n" "${FAKE_DOCKER_API_VERSION:-1.47}" ;;\n'
    "    ps)\n"
    '        n=$(( $(cat "$QA_OUTPUT/ps_calls" 2>/dev/null || echo 0) + 1 ))\n'
    '        printf "%s" "$n" > "$QA_OUTPUT/ps_calls"\n'
    '        [ "${FAKE_DOCKER_PS_FAILS_AT-}" != "$n" ] || exit 1\n'
    "        IFS=';' read -r -a entries <<< \"${FAKE_DOCKER_PS_SEQUENCE-};\"\n"
    '        [ "$n" -le "${#entries[@]}" ] || n=${#entries[@]}\n'
    "        printf '%s\\n' \"${entries[n-1]}\" | tr ',' '\\n' ;;\n"
    '    stop) [ -z "${FAKE_DOCKER_STOP_FAILS-}" ] || exit 1 ;;\n'
    '    rm) [ "$2" != -f ] || [ -z "${FAKE_DOCKER_RM_FAILS-}" ] || exit 1 ;;\n'
    "    network)\n"
    '        name="${!#}"\n'
    '        if [ "$2" = create ]; then [ -z "${FAKE_DOCKER_STATE_DIR-}" ] || : > "$FAKE_DOCKER_STATE_DIR/$name"; exit 0; fi\n'
    '        [ -z "${FAKE_DOCKER_STATE_DIR-}" ] || [ -e "$FAKE_DOCKER_STATE_DIR/$name" ] || exit 1\n'
    "        printf '%s\\n' \"${FAKE_DOCKER_IPAM-}\" | tr ';' '\\n' | while IFS='=' read -r network ipam; do\n"
    '            if [ "$network" = "$name" ]; then printf "%s\\n" "$ipam"; fi\n'
    "        done ;;\n"
    "esac\n"
)


@pytest.fixture
def run_launcher(tmp_path: Path) -> Path:
    """A launcher whose fake engine records every call and ``cp``s out a file naming the image given to ``create``.

    The engine reports API ``FAKE_DOCKER_API_VERSION`` (default 1.47). ``network inspect NAME`` prints the "subnet gateway"
    part of each ``NAME=subnet gateway`` entry in ``FAKE_DOCKER_IPAM`` (entries separated by ";") and, with
    ``FAKE_DOCKER_STATE_DIR`` set, fails for every network that ``network create`` has not made yet.

    ``ps`` prints the names of ``FAKE_DOCKER_PS_SEQUENCE``: one listing per call, separated by ";", the names of a listing
    separated by "," (an empty entry is an empty listing) and the last listing repeating. ``FAKE_DOCKER_PS_FAILS_AT=N``
    makes the Nth ``ps`` fail; ``FAKE_DOCKER_STOP_FAILS`` and ``FAKE_DOCKER_RM_FAILS`` (only for ``rm -f``) make those fail.
    """
    return _launcher_with(tmp_path, RECORDING_DOCKER)


def _launch(launcher: Path, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed Bash command runs only the tmp_path launcher fixture.
        ["/bin/bash", str(launcher), *args],
        cwd=launcher.parent.parent,
        env={
            "PATH": f"{launcher.parent / 'bin'}:/usr/bin:/bin",
            "HOME": str(launcher.parent),
            "QA_OUTPUT": str(launcher.parent),
            **env,
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )


def _build(launcher: Path, env_file: str) -> subprocess.CompletedProcess[str]:
    return _launch(launcher, "--build-only", ENV_FILE=env_file)


def _calls(launcher: Path) -> list[list[str]]:
    log = launcher.parent / "calls"
    if not log.exists():
        return []
    return [line.split("\x1f")[:-1] for line in log.read_text(encoding="utf-8").splitlines()]


@pytest.mark.parametrize("absolute", [False, True], ids=["relative", "absolute"])
@pytest.mark.parametrize("filename", ["engine.env", "engine qa.env"])
def test_build_sources_env_path_and_preserves_values(launcher: Path, absolute: bool, filename: str) -> None:
    # Given a shell env file with quoted values and a fake Docker executable.
    env_path = launcher.parent / filename
    env_path.write_text(
        "IMAGE_NAME='maraclaw-engine:qa'\n"
        "QA_VALUE='space \"quote\" = $HOME'\n"
        'CORS_ORIGINS=\'["https://one.example", "https://two.example"]\'\n'
        "QA_EMPTY=''\n"
        "MARACLAW_PIP_INDEX_URL='https://packages.example/simple?label=two words'\n",
        encoding="utf-8",
    )

    # When the launcher builds from a different working directory.
    result = _build(launcher, str(env_path) if absolute else filename)

    # Then Docker receives the sourced exports and each build argument intact.
    assert result.returncode == 0, result.stdout + result.stderr
    assert (launcher.parent / "args").read_bytes().split(b"\0") == [
        b"build",
        b"--build-arg",
        b"MARACLAW_PIP_INDEX_URL=https://packages.example/simple?label=two words",
        b"-t",
        b"maraclaw-engine:qa",
        b"-f",
        b"Dockerfile",
        b".",
        b"",
    ]
    assert (launcher.parent / "values").read_bytes().split(b"\0") == [
        b'space "quote" = $HOME',
        b'["https://one.example", "https://two.example"]',
        b"",
        b"",
    ]


@pytest.mark.parametrize("contents", ["", "# no settings\n", "HOME='/synthetic-home'\n"])
def test_build_accepts_env_without_forwardable_keys(launcher: Path, contents: str) -> None:
    # Given an env file with no application keys.
    (launcher.parent / "engine.env").write_text(contents, encoding="utf-8")

    # When the launcher builds using that relative env path.
    result = _build(launcher, "engine.env")

    # Then key collection does not abort before the build.
    assert result.returncode == 0, result.stdout + result.stderr
    assert (launcher.parent / "args").read_bytes().split(b"\0") == [
        b"build",
        b"-t",
        b"maraclaw-engine:local",
        b"-f",
        b"Dockerfile",
        b".",
        b"",
    ]


def test_docker_run_uses_narrow_bwrap_caps() -> None:
    source = SCRIPT.read_text(encoding="utf-8")
    assert "--cap-add=ALL" not in source
    run_flags = {line.strip().rstrip("\\").strip() for line in source.splitlines()}
    assert "--privileged" not in run_flags
    for cap in ("SYS_ADMIN", "SETUID", "SETGID", "SYS_CHROOT", "SETPCAP", "NET_ADMIN", "SYS_PTRACE"):
        assert f"--cap-add={cap}" in source
    assert "--security-opt seccomp=unconfined" in source
    assert "sandbox escape can reach the host" in source


def test_docker_run_exposes_host_docker_for_agent_containers() -> None:
    source = SCRIPT.read_text(encoding="utf-8")
    assert 'network inspect "$DOCKER_NETWORK"' in source
    assert 'network create "$DOCKER_NETWORK"' in source
    assert '--network "$DOCKER_NETWORK"' in source
    assert "--network-alias maraclaw-engine" in source
    assert "/var/run/docker.sock" in source
    assert '-v "${DOCKER_SOCK}:/var/run/docker.sock"' in source
    assert '-v "${DATA_DIR}:${DATA_DIR}"' in source
    assert '-e "AGENT_DATA_DIR=${AGENT_DATA_DIR}"' in source
    assert '-e "STORAGE_LOCAL_ROOT=${AGENT_DATA_DIR}"' in source
    assert '-e "DOCKER_NETWORK=${DOCKER_NETWORK}"' in source
    assert '[ "$key" = "DOCKER_NETWORK" ] && continue' in source
    assert '[ "$key" = "STORAGE_LOCAL_ROOT" ] && continue' in source
    assert '-v "${DOCKER_CLI_HOST}:/usr/local/bin/docker:ro"' in source
    assert '-v "${SCRIPT_DIR}/entrypoint.sh:/app/entrypoint.sh:ro"' in source


def test_run_mounts_the_dockerfile_cli_fetched_once_per_image(run_launcher: Path) -> None:
    # Given a data directory still holding a CLI that an older launcher cached under a fixed name.
    stale = run_launcher.parent / ".docker-data" / ".bin" / "docker"
    stale.parent.mkdir(parents=True)
    _ = stale.write_text("docker:29.9.0-cli", encoding="utf-8")
    stale.chmod(0o755)
    dockerfile = re.search(r"^FROM (\S+) AS dockercli$", DOCKERFILE.read_text(encoding="utf-8"), re.MULTILINE)
    assert dockerfile is not None
    other = "registry.example/docker:qa-cli"

    # When the launcher starts twice with its default CLI image, then once with another image.
    runs = [
        _launch(run_launcher, "--no-build"),
        _launch(run_launcher, "--no-build"),
        _launch(run_launcher, "--no-build", DOCKER_CLI_IMAGE=other),
    ]

    # Then the default is the Dockerfile's image, each image is fetched once, and each run mounts its own CLI.
    assert [run.returncode for run in runs] == [0, 0, 0], [run.stdout + run.stderr for run in runs]
    log = (run_launcher.parent / "calls").read_text(encoding="utf-8")
    calls = [line.split("\x1f")[:-1] for line in log.splitlines()]
    assert [call[-1] for call in calls if call[0] == "create"] == [dockerfile[1], other]
    mounted = [
        Path(arg.removesuffix(":/usr/local/bin/docker:ro")).read_text(encoding="utf-8")
        for call in calls
        if call[0] == "run"
        for arg in call
        if arg.endswith(":/usr/local/bin/docker:ro")
    ]
    assert mounted == [dockerfile[1], dockerfile[1], other]


def test_entrypoint_grants_app_user_docker_socket_group() -> None:
    source = ENTRYPOINT.read_text(encoding="utf-8")
    assert "/var/run/docker.sock" in source
    assert "usermod -aG" in source
    assert "gosu maraclaw" in source
    assert "chmod 666" not in source
    assert "do not chmod the host socket" in source


STOP_TIMEOUTS = pytest.mark.parametrize(
    ("contents", "stop_timeout"),
    [
        ("", DEFAULT_STOP_TIMEOUT),
        ("SHUTDOWN_HTTP_GRACE_SECONDS=20\nSHUTDOWN_CLEANUP_BUDGET_SECONDS=60\n", "90"),
        ("SHUTDOWN_HTTP_GRACE_SECONDS=20\nUVICORN_TIMEOUT_GRACEFUL_SHUTDOWN=25\n", "110"),
    ],
    ids=["defaults", "settings", "uvicorn override"],
)


@STOP_TIMEOUTS
def test_run_stop_timeout_covers_uvicorn_window_cleanup_budget_and_margin(
    run_launcher: Path, contents: str, stop_timeout: str
) -> None:
    # Given an env file that may set the uvicorn window and the cleanup budget.
    _ = (run_launcher.parent / "engine.env").write_text(contents, encoding="utf-8")

    # When the launcher starts the container.
    result = _launch(run_launcher, "--no-build", ENV_FILE="engine.env")

    # Then docker run allows the window, the budget and the margin between SIGTERM and SIGKILL.
    assert result.returncode == 0, result.stdout + result.stderr
    runs = [call for call in _calls(run_launcher) if call[0] == "run"]
    assert len(runs) == 1
    assert runs[0][runs[0].index("--stop-timeout") + 1] == stop_timeout
    assert DEFAULT_STOP_TIMEOUT == "115"


def test_run_refuses_a_shutdown_setting_that_is_not_whole_seconds(run_launcher: Path) -> None:
    # Given an env file whose cleanup budget is not a number of seconds.
    _ = (run_launcher.parent / "engine.env").write_text("SHUTDOWN_CLEANUP_BUDGET_SECONDS=soon\n", encoding="utf-8")

    # When the launcher starts.
    result = _launch(run_launcher, "--no-build", ENV_FILE="engine.env")

    # Then it fails before touching any container.
    assert result.returncode != 0
    assert "SHUTDOWN_CLEANUP_BUDGET_SECONDS" in result.stderr
    assert _calls(run_launcher) == []


ALL_LAUNCHERS = pytest.mark.parametrize("app", LAUNCHERS)
BOUND = ["max-size=10m", "max-file=3"]


@pytest.fixture
def log_launcher(tmp_path: Path, app: str) -> Path:
    return _launcher_with(tmp_path, RECORDING_DOCKER, LAUNCHERS[app])


def _docker_run(launcher: Path, *args: str, **env: str) -> list[str]:
    result = _launch(launcher, "--no-build", *args, **env)
    assert result.returncode == 0, result.stdout + result.stderr
    runs = [call for call in _calls(launcher) if call[0] == "run"]
    assert len(runs) == 1
    return runs[0]


def _log_opts(run: list[str]) -> list[str]:
    return [run[index + 1] for index, arg in enumerate(run) if arg == "--log-opt"]


@ALL_LAUNCHERS
@pytest.mark.parametrize("driver", ["json-file", "local"])
def test_run_bounds_logs_under_json_file_and_local(log_launcher: Path, driver: str) -> None:
    # Given a daemon whose default logging driver rotates by size.
    # When the launcher starts the container.
    run = _docker_run(log_launcher, QA_LOG_DRIVER=driver)

    # Then docker run carries the default size and file bound.
    assert _log_opts(run) == BOUND


@ALL_LAUNCHERS
@pytest.mark.parametrize("driver", ["journald", "awslogs", "syslog", "none", ""], ids=repr)
def test_run_passes_no_size_options_under_other_drivers(log_launcher: Path, driver: str) -> None:
    # Given a daemon whose driver rejects or ignores max-size, or reports no driver at all.
    # When the launcher starts the container.
    run = _docker_run(log_launcher, QA_LOG_DRIVER=driver)

    # Then docker run gets no log options.
    assert "--log-opt" not in run
    assert not any(arg.startswith(("max-size", "max-file")) for arg in run)


@ALL_LAUNCHERS
def test_run_passes_no_size_options_when_the_daemon_driver_cannot_be_read(log_launcher: Path) -> None:
    # Given an engine whose info command fails.
    # When the launcher starts the container.
    run = _docker_run(log_launcher, QA_INFO_FAILS="1")

    # Then an unknown driver is never given size options.
    assert "--log-opt" not in run


@ALL_LAUNCHERS
@pytest.mark.parametrize(
    ("daemon", "extra", "bounded"),
    [
        ("json-file", ["--log-driver", "journald"], False),
        ("json-file", ["--log-driver=awslogs"], False),
        ("json-file", ["--", "--log-driver", "journald"], False),
        ("json-file", ["--log-driver", "local", "--log-driver", "journald"], False),
        ("journald", ["--log-driver", "json-file"], True),
        ("journald", ["--log-driver=local"], True),
    ],
    ids=["separate", "joined", "after-separator", "last-wins", "json-file-over-journald", "local-over-journald"],
)
def test_run_follows_an_explicit_log_driver_over_the_daemon_default(
    log_launcher: Path, daemon: str, extra: list[str], bounded: bool
) -> None:
    # Given a daemon default and an operator who passes --log-driver through to docker run.
    # When the launcher starts the container.
    run = _docker_run(log_launcher, *extra, QA_LOG_DRIVER=daemon)

    # Then the explicit driver decides the bound and still reaches docker run, just before the image.
    passed = [arg for arg in extra if arg != "--"]
    assert run[-1 - len(passed) : -1] == passed
    assert _log_opts(run) == (BOUND if bounded else [])


@ALL_LAUNCHERS
def test_run_honors_the_log_bound_overrides(log_launcher: Path) -> None:
    # Given a size and a file count set in the environment.
    # When the launcher starts the container under json-file.
    run = _docker_run(log_launcher, QA_LOG_DRIVER="json-file", CONTAINER_LOG_MAX_SIZE="50m", CONTAINER_LOG_MAX_FILE="5")

    # Then docker run carries them in place of the defaults.
    assert _log_opts(run) == ["max-size=50m", "max-file=5"]


@ALL_LAUNCHERS
@pytest.mark.parametrize(("size", "count"), [("ten", "3"), ("0", "3"), ("10m", "0"), ("10m", "many")])
def test_run_refuses_an_unusable_log_bound_before_touching_any_container(
    log_launcher: Path, size: str, count: str
) -> None:
    # Given a size or a file count docker run would reject.
    # When the launcher starts.
    result = _launch(
        log_launcher,
        "--no-build",
        QA_LOG_DRIVER="json-file",
        CONTAINER_LOG_MAX_SIZE=size,
        CONTAINER_LOG_MAX_FILE=count,
    )

    # Then it fails before any container is removed or created.
    assert result.returncode != 0
    assert "CONTAINER_LOG_MAX_SIZE" in result.stderr
    assert _calls(log_launcher) == []


IPAM = "n=172.20.0.0/16 172.20.0.1;n_edge=172.21.0.0/16 172.21.0.1;bridge=172.17.0.0/16 172.17.0.1"
NETWORK_FLAGS = {
    "engine": [
        ("--network", "n"),
        ("--network-alias", "maraclaw-engine"),
        ("--network", "name=n_edge,alias=maraclaw-engine"),
    ],
    "web-e": [("--network", "n_edge")],
    "web-a": [("--network", "n_edge")],
}


def _network_flags(run: list[str]) -> list[tuple[str, str]]:
    return [(arg, run[index + 1]) for index, arg in enumerate(run) if arg.startswith("--network")]


def _trusted_proxies(run: list[str]) -> list[str]:
    values = [arg for arg in run if arg.startswith("TRUSTED_PROXIES")]
    assert len(values) == 1, values
    return TypeAdapter(list[str]).validate_json(values[0].removeprefix("TRUSTED_PROXIES="))


def _containers_touched(launcher: Path) -> list[list[str]]:
    return [call for call in _calls(launcher) if call[0] in {"ps", "stop", "rm", "run"}]


def _system_tools_without_docker(tmp_path: Path) -> str:
    """/usr/bin and /bin as symlinks without docker or podman, so a host Docker cannot stand in for the fake engine."""
    tools = tmp_path / "system tools"
    tools.mkdir()
    for directory in (Path("/usr/bin"), Path("/bin")):
        for tool in directory.iterdir():
            link = tools / tool.name
            if tool.name not in {"docker", "podman"} and not link.exists(follow_symlinks=False):
                link.symlink_to(tool)
    return str(tools)


@ALL_LAUNCHERS
def test_run_wires_caddy_to_the_engine_only_over_the_edge_network(log_launcher: Path, app: str) -> None:
    # Given the engine network n, whose edge network is n_edge.
    # When the launcher starts its container.
    run = _docker_run(log_launcher, DOCKER_NETWORK="n", FAKE_DOCKER_IPAM=IPAM)

    # Then the engine keeps n first with its legacy alias and gets the same alias on n_edge; Caddy joins n_edge alone.
    assert _network_flags(run) == NETWORK_FLAGS[app]


@ALL_LAUNCHERS
def test_run_creates_a_missing_edge_network_as_an_ipv4_bridge(log_launcher: Path, app: str, tmp_path: Path) -> None:
    # Given a daemon without any network yet.
    state = tmp_path / "networks"
    state.mkdir()

    # When the launcher starts its container.
    _ = _docker_run(log_launcher, DOCKER_NETWORK="n", FAKE_DOCKER_STATE_DIR=str(state))

    # Then it creates the edge network as a plain IPv4 bridge before docker run; only the engine still creates n.
    calls = _calls(log_launcher)
    edge = ["network", "create", "--driver", "bridge", "--ipv6=false", "n_edge"]
    engine = [["network", "create", "n"]] if app == "engine" else []
    assert [call for call in calls if call[:2] == ["network", "create"]] == [*engine, edge]
    assert calls.index(edge) < next(index for index, call in enumerate(calls) if call[0] == "run")


def test_run_trusts_every_edge_address_but_the_gateway_and_nothing_guests_can_hold(run_launcher: Path) -> None:
    # Given the guests' network n, the edge network and the default bridge, each with its gateway at .1.
    # When the engine starts.
    trusted = _trusted_proxies(_docker_run(run_launcher, DOCKER_NETWORK="n", FAKE_DOCKER_IPAM=IPAM))

    # Then the trusted networks are disjoint, strictly inside the edge subnet, and cover all of it but the gateway.
    edge = IPv4Network("172.21.0.0/16")
    networks = [IPv4Network(entry) for entry in trusted]
    assert all(network.subnet_of(edge) and network != edge for network in networks)
    assert not any(first.overlaps(second) for first, second in combinations(networks, 2))
    assert sum(network.num_addresses for network in networks) == edge.num_addresses - 1 == 65535
    assert not any(IPv4Address("172.21.0.1") in network for network in networks)
    # And nothing of n or the bridge is trusted, and the engine's TRUSTED_PROXIES validator accepts every entry.
    untrusted = [IPv4Network("172.20.0.0/16"), IPv4Network("172.17.0.0/16")]
    assert not any(network.overlaps(other) for network in networks for other in untrusted)
    assert trusted == Settings.model_validate({"TRUSTED_PROXIES": trusted}).TRUSTED_PROXIES


@pytest.mark.parametrize(
    ("shell", "env_file"),
    [
        ({"TRUSTED_LOAD_BALANCERS": "10.0.0.0/16,10.1.2.3"}, ""),
        ({}, "TRUSTED_LOAD_BALANCERS='10.0.0.0/16 10.1.2.3'\n"),
        ({"TRUSTED_LOAD_BALANCERS": "10.0.0.0/16, 10.1.2.3"}, "TRUSTED_LOAD_BALANCERS=10.9.0.0/16\n"),
    ],
    ids=["shell", "env file", "shell over env file"],
)
def test_run_appends_the_operator_load_balancers_after_the_edge_network(
    run_launcher: Path, shell: dict[str, str], env_file: str
) -> None:
    # Given load balancers listed in the shell, in the env file, or in both.
    _ = (run_launcher.parent / "engine.env").write_text(env_file, encoding="utf-8")

    # When the engine starts.
    run = _docker_run(run_launcher, DOCKER_NETWORK="n", FAKE_DOCKER_IPAM=IPAM, ENV_FILE="engine.env", **shell)

    # Then the shell's list (else the env file's) follows the 16 edge networks, each entry as a canonical CIDR.
    trusted = _trusted_proxies(run)
    assert len(trusted) == 18
    assert trusted[-2:] == ["10.0.0.0/16", "10.1.2.3/32"]


@pytest.mark.parametrize("entry", ["172.16.0.0/12", "172.17.5.0/24", "10.0.0.1/24", "10.0.0.300", "fd00::/8"])
def test_run_refuses_a_load_balancer_inside_a_docker_network_or_not_canonical_ipv4(
    run_launcher: Path, entry: str
) -> None:
    # Given a load balancer entry that overlaps n or the bridge, has host bits, is no address, or is IPv6.
    # When the engine starts.
    result = _launch(
        run_launcher, "--no-build", DOCKER_NETWORK="n", FAKE_DOCKER_IPAM=IPAM, TRUSTED_LOAD_BALANCERS=entry
    )

    # Then it fails naming the entry, before any container is listed, removed or started.
    assert result.returncode != 0
    assert f"TRUSTED_LOAD_BALANCERS entry '{entry}'" in result.stderr
    assert _containers_touched(run_launcher) == []


@pytest.mark.parametrize(
    ("shell", "env_file"),
    [
        ({}, 'TRUSTED_PROXIES=["10.0.0.0/8"]\n'),
        ({"TRUSTED_PROXIES": '["10.0.0.0/8"]'}, ""),
        ({"TRUSTED_PROXIES": "10.0.0.0/8"}, "TRUSTED_PROXIES='[]'\n"),
    ],
    ids=["env file", "shell", "shell under an empty env file value"],
)
def test_run_refuses_a_configured_trusted_proxies_list(
    run_launcher: Path, shell: dict[str, str], env_file: str
) -> None:
    # Given a TRUSTED_PROXIES list the launcher would otherwise have to merge with the derived one.
    _ = (run_launcher.parent / "engine.env").write_text(env_file, encoding="utf-8")

    # When the engine starts.
    result = _launch(run_launcher, "--no-build", ENV_FILE="engine.env", **shell)

    # Then it fails before calling the container engine at all.
    assert result.returncode != 0
    assert "TRUSTED_PROXIES is derived by start-from-docker.sh" in result.stderr
    assert _calls(run_launcher) == []


@pytest.mark.parametrize("value", ["[]", "'[]'", ""])
def test_run_replaces_an_empty_trusted_proxies_list_from_the_env_file(run_launcher: Path, value: str) -> None:
    # Given the env file's empty TRUSTED_PROXIES (as in .env.example).
    _ = (run_launcher.parent / "engine.env").write_text(f"TRUSTED_PROXIES={value}\n", encoding="utf-8")

    # When the engine starts.
    run = _docker_run(run_launcher, DOCKER_NETWORK="n", FAKE_DOCKER_IPAM=IPAM, ENV_FILE="engine.env")

    # Then exactly one TRUSTED_PROXIES reaches docker run: the derived list, not the forwarded env file key.
    assert len(_trusted_proxies(run)) == 16


@pytest.mark.parametrize("value", ["abc", "30", "64"])
def test_run_refuses_a_keep_alive_that_caddy_could_outlast(run_launcher: Path, value: str) -> None:
    # Given a uvicorn keep-alive that is not seconds, or not above Caddy's 60 s keepalive with a 5 s margin.
    _ = (run_launcher.parent / "engine.env").write_text(f"UVICORN_TIMEOUT_KEEP_ALIVE={value}\n", encoding="utf-8")

    # When the engine starts.
    result = _launch(run_launcher, "--no-build", ENV_FILE="engine.env")

    # Then it fails before calling the container engine at all.
    assert result.returncode != 0
    assert "UVICORN_TIMEOUT_KEEP_ALIVE must be whole seconds >= 65" in result.stderr
    assert _calls(run_launcher) == []


def test_run_forwards_a_longer_keep_alive_to_the_engine(run_launcher: Path) -> None:
    # Given an env file keep-alive above the minimum.
    _ = (run_launcher.parent / "engine.env").write_text("UVICORN_TIMEOUT_KEEP_ALIVE=90\n", encoding="utf-8")

    # When the engine starts.
    run = _docker_run(run_launcher, ENV_FILE="engine.env")

    # Then docker run forwards it like every other env file key.
    assert run[run.index("UVICORN_TIMEOUT_KEEP_ALIVE") - 1] == "-e"


def test_run_refuses_a_docker_engine_older_than_25_before_touching_any_container(run_launcher: Path) -> None:
    # Given a daemon on API 1.43, which cannot attach a new container to two networks.
    # When the engine starts.
    result = _launch(
        run_launcher, "--no-build", DOCKER_NETWORK="n", FAKE_DOCKER_IPAM=IPAM, FAKE_DOCKER_API_VERSION="1.43"
    )

    # Then it fails before any container is listed, removed or started.
    assert result.returncode != 0
    assert "Docker Engine 25+ (API 1.44) is required" in result.stderr
    assert _containers_touched(run_launcher) == []


@pytest.mark.parametrize(
    ("ipam", "warning"),
    [
        ("", "could not read IPv4 subnets of 'n_edge'"),
        ("n_edge=fd00:1::/64 fd00:1::1", "IPv6 subnet fd00:1::/64 on 'n_edge' is not trusted"),
    ],
    ids=["unreadable", "ipv6 only"],
)
def test_run_trusts_no_proxy_when_the_edge_network_has_no_ipv4_subnet(
    run_launcher: Path, ipam: str, warning: str
) -> None:
    # Given an edge network whose IPv4 subnet cannot be read.
    # When the engine starts.
    result = _launch(run_launcher, "--no-build", DOCKER_NETWORK="n", FAKE_DOCKER_IPAM=ipam)

    # Then it still starts, trusting nobody's forwarded address, and says why.
    assert result.returncode == 0, result.stdout + result.stderr
    runs = [call for call in _calls(run_launcher) if call[0] == "run"]
    assert len(runs) == 1
    assert _trusted_proxies(runs[0]) == []
    assert warning in result.stderr


def test_run_refuses_podman_before_touching_any_container(run_launcher: Path, tmp_path: Path) -> None:
    # Given podman as the only container engine on PATH.
    bin_dir = run_launcher.parent / "bin"
    _ = (bin_dir / "docker").rename(bin_dir / "podman")

    # When the engine starts.
    result = _launch(run_launcher, "--no-build", PATH=f"{bin_dir}:{_system_tools_without_docker(tmp_path)}")

    # Then it refuses podman before calling it at all.
    assert result.returncode != 0
    assert "podman cannot run the engine" in result.stderr
    assert _calls(run_launcher) == []


CONTAINER = "maraclaw-engine"


@pytest.fixture
def replace_launcher(run_launcher: Path) -> Path:
    """run_launcher whose `sleep` returns at once and records its arguments, one line per call, in ``sleeps``."""
    sleep = run_launcher.parent / "bin" / "sleep"
    _ = sleep.write_text('#!/bin/bash\nprintf "%s\\n" "$*" >> "$QA_OUTPUT/sleeps"\n', encoding="utf-8")
    sleep.chmod(0o755)
    return run_launcher


def _replace(launcher: Path, *listings: str, **env: str) -> subprocess.CompletedProcess[str]:
    """Start the launcher over the container listings given in call order (see RECORDING_DOCKER)."""
    return _launch(
        launcher,
        "--no-build",
        **{
            "DOCKER_NETWORK": "n",
            "FAKE_DOCKER_IPAM": IPAM,
            "FAKE_DOCKER_PS_SEQUENCE": ";".join(listings),
            "ENGINE_REMOVAL_WAIT_SECONDS": "3",
            **env,
        },
    )


def _replacement_calls(launcher: Path) -> list[list[str]]:
    """The calls that list, stop, remove or start the engine container, in order; the CLI helper's own `rm` is left out."""
    return [call for call in _calls(launcher) if call[0] in {"ps", "stop", "run"} or call[:2] == ["rm", "-f"]]


def _verbs(launcher: Path) -> list[str]:
    return [call[0] for call in _replacement_calls(launcher)]


def _sleeps(launcher: Path) -> list[str]:
    log = launcher.parent / "sleeps"
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


@STOP_TIMEOUTS
def test_run_stops_the_previous_engine_for_the_stop_timeout_before_removing_it(
    replace_launcher: Path, contents: str, stop_timeout: str
) -> None:
    # Given an engine container from an earlier deploy and an env file that may set the shutdown windows.
    _ = (replace_launcher.parent / "engine.env").write_text(contents, encoding="utf-8")

    # When the launcher replaces it.
    result = _replace(replace_launcher, f"other,{CONTAINER}", ENV_FILE="engine.env")

    # Then it lists, stops the old container for as long as the new one's stop timeout, removes it, and only then runs.
    assert result.returncode == 0, result.stdout + result.stderr
    calls = _replacement_calls(replace_launcher)
    assert [call[0] for call in calls] == ["ps", "stop", "rm", "run"]
    assert calls[0] == ["ps", "-a", "--format", "{{.Names}}"]
    assert calls[1] == ["stop", "-t", stop_timeout, CONTAINER]
    assert calls[2] == ["rm", "-f", CONTAINER]
    assert calls[3][calls[3].index("--stop-timeout") + 1] == stop_timeout
    assert _sleeps(replace_launcher) == []


def test_run_replaces_a_container_that_cannot_be_stopped_after_warning(replace_launcher: Path) -> None:
    # Given an engine container whose stop fails.
    # When the launcher replaces it.
    result = _replace(replace_launcher, CONTAINER, FAKE_DOCKER_STOP_FAILS="1")

    # Then it warns on stderr that the drain may not have run, and still removes the container and starts the new one.
    assert result.returncode == 0, result.stdout + result.stderr
    assert _verbs(replace_launcher) == ["ps", "stop", "rm", "run"]
    assert [line for line in result.stderr.splitlines() if "WARNING" in line and CONTAINER in line] != []


@pytest.mark.parametrize(
    "listing", ["", "other", f"{CONTAINER}-old,old-{CONTAINER}"], ids=["empty", "other", "names containing it"]
)
def test_run_neither_stops_nor_removes_when_no_container_has_the_name(replace_launcher: Path, listing: str) -> None:
    # Given a first deploy: no container is called maraclaw-engine, even if some name contains it.
    # When the launcher starts.
    result = _replace(replace_launcher, listing)

    # Then it stops and removes nothing, says nothing, and starts the container.
    assert result.returncode == 0, result.stdout + result.stderr
    assert _verbs(replace_launcher) == ["ps", "run"]
    # The host-disk warning is the one stderr line that depends on the machine running the test.
    assert [line for line in result.stderr.splitlines() if "free on the host disk" not in line] == []
    assert _sleeps(replace_launcher) == []


def test_run_starts_once_the_name_leaves_the_listing_after_a_failed_removal(replace_launcher: Path) -> None:
    # Given a --rm container that the daemon is still removing: rm -f fails and the next listing no longer has it.
    # When the launcher replaces it.
    result = _replace(replace_launcher, CONTAINER, "", FAKE_DOCKER_RM_FAILS="1")

    # Then it starts the new container without waiting.
    assert result.returncode == 0, result.stdout + result.stderr
    assert _verbs(replace_launcher) == ["ps", "stop", "rm", "ps", "run"]
    assert _sleeps(replace_launcher) == []


def test_run_waits_while_the_name_is_still_listed_after_a_failed_removal(replace_launcher: Path) -> None:
    # Given a removal that fails and a name that is still listed once more before it is gone.
    # When the launcher replaces the container.
    result = _replace(replace_launcher, CONTAINER, CONTAINER, "", FAKE_DOCKER_RM_FAILS="1")

    # Then it waits one second and looks again before it starts the new container.
    assert result.returncode == 0, result.stdout + result.stderr
    assert _verbs(replace_launcher) == ["ps", "stop", "rm", "ps", "ps", "run"]
    assert _sleeps(replace_launcher) == ["1"]


@pytest.mark.parametrize(("wait", "sleeps"), [("2", ["1", "1"]), ("0", [])], ids=["two seconds", "no wait"])
def test_run_refuses_to_start_while_the_name_stays_listed(replace_launcher: Path, wait: str, sleeps: list[str]) -> None:
    # Given a removal that fails and a name that stays listed.
    # When the launcher replaces the container with the given bound.
    result = _replace(replace_launcher, CONTAINER, FAKE_DOCKER_RM_FAILS="1", ENGINE_REMOVAL_WAIT_SECONDS=wait)

    # Then it gives up after one look per second of the bound and never starts the new container.
    assert result.returncode != 0
    assert "ENGINE_REMOVAL_WAIT_SECONDS" in result.stderr
    assert "run" not in _verbs(replace_launcher)
    assert _sleeps(replace_launcher) == sleeps


def test_run_touches_nothing_when_the_first_listing_fails(replace_launcher: Path) -> None:
    # Given a container engine whose first listing fails, so a first deploy cannot be told from a running engine.
    # When the launcher starts.
    result = _replace(replace_launcher, CONTAINER, FAKE_DOCKER_PS_FAILS_AT="1")

    # Then it fails without stopping, removing or starting anything.
    assert result.returncode != 0
    assert _verbs(replace_launcher) == ["ps"]


def test_run_does_not_start_when_a_listing_fails_while_waiting(replace_launcher: Path) -> None:
    # Given a removal that fails and a listing that fails while the launcher waits for it.
    # When the launcher replaces the container.
    result = _replace(replace_launcher, CONTAINER, FAKE_DOCKER_RM_FAILS="1", FAKE_DOCKER_PS_FAILS_AT="2")

    # Then it fails instead of guessing that the name is gone.
    assert result.returncode != 0
    assert _verbs(replace_launcher) == ["ps", "stop", "rm", "ps"]


@pytest.mark.parametrize("value", ["soon", "-1", "2.5", "1 2"])
def test_run_refuses_a_removal_wait_that_is_not_whole_seconds(run_launcher: Path, value: str) -> None:
    # Given a removal wait that is not a number of seconds.
    # When the launcher starts.
    result = _launch(run_launcher, "--no-build", ENGINE_REMOVAL_WAIT_SECONDS=value)

    # Then it fails before calling the container engine at all.
    assert result.returncode != 0
    assert "ENGINE_REMOVAL_WAIT_SECONDS" in result.stderr
    assert _calls(run_launcher) == []


@pytest.mark.parametrize("app", ["web-e", "web-a"])
def test_web_launchers_still_remove_the_previous_container_without_stopping_it(log_launcher: Path, app: str) -> None:
    # Given a previous web container.
    name = f"maraclaw-{app}"

    # When the web launcher starts.
    _ = _docker_run(log_launcher, DOCKER_NETWORK="n", FAKE_DOCKER_IPAM=IPAM, FAKE_DOCKER_PS_SEQUENCE=name)

    # Then it removes the container by force as before and never stops it.
    calls = _calls(log_launcher)
    assert ["rm", "-f", name] in calls
    assert not any(call[0] == "stop" for call in calls)
