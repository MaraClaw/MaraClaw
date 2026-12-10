import itertools
import re
import shlex
import subprocess
from pathlib import Path, PurePosixPath
from typing import Final

import pytest
from scripts.fetch_docling_models import MODELS, RAPIDOCR_DIRECTORY, RAPIDOCR_FILES, WEIGHT_DIRECTORIES

from app.core.domain.documents import DocumentType
from app.services.document_parser.docling_adapter import ParseOptions, _format_option, _ocr_options

DOCKERFILE: Final = Path(__file__).resolve().parents[1] / "Dockerfile"
PRODUCTION_STAGE: Final = "FROM python:3.15.3-slim-trixie AS production"
MODELS_STAGE: Final = "FROM deps AS models"
MODEL_WEIGHTS: Final = "/opt/docling-models"
FETCH_SCRIPT: Final = "/tmp/fetch_docling_models.py"
TORCH_CPU_INDEX: Final = "https://download.pytorch.org/whl/cpu"
APT_INSTALL: Final = "apt-get install -y --no-install-recommends"
APPROVED_DIRECT_PINS: Final = (
    "tini=0.19.0-3+b8",
    "curl=8.14.1-2+deb13u7",
    "bubblewrap=0.12.0-1~deb13u1",
    "chromium=156.0.8078.129-1~deb13u1",
)
REGRESSION_CASES: Final = (
    ("ARG TINI_VERSION=0.19.0-3+b8", "ARG TINI_VERSION=0.19.0-3+b7", "stale tini pin"),
    ("curl=8.14.1-2+deb13u7", "curl=8.14.1-2+deb13u5", "stale curl pin"),
    ("bubblewrap=0.12.0-1~deb13u1", "bubblewrap=0.11.0-2+deb13u1", "stale bubblewrap pin"),
    ("chromium=156.0.8078.129-1~deb13u1", "chromium=156.0.8078.114-1~deb13u1", "stale Chromium pin"),
    ("curl=8.14.1-2+deb13u7", "", "missing curl direct entry"),
    ("curl=8.14.1-2+deb13u7", "curl", "unpinned curl direct entry"),
    (
        "curl=8.14.1-2+deb13u7",
        f"{APPROVED_DIRECT_PINS[1]} {chr(92)}{chr(10)}        {APPROVED_DIRECT_PINS[1]}",
        "duplicate curl direct entry",
    ),
    (
        "chromium=156.0.8078.129-1~deb13u1",
        "chromium=156.0.8078.129-1",
        "non-security Chromium replacement",
    ),
)


def _production_direct_apt_entries(source: str) -> tuple[str, ...]:
    production_stage = source.partition(PRODUCTION_STAGE)[2].partition("\nFROM ")[0]
    tini_version = production_stage.partition("ARG TINI_VERSION=")[2].partition("\n")[0]
    apt_install = production_stage.partition(APT_INSTALL)[2].replace("${TINI_VERSION}", tini_version)
    entries: list[str] = []
    for raw_line in apt_install.splitlines()[1:]:
        entry = raw_line.strip().removesuffix("\\").strip().removesuffix("&&").strip()
        if entry.startswith("fc-cache"):
            break
        if "=" in entry:
            entries.append(entry.strip("\"'"))
    return tuple(entries)


def _production_direct_pins(source: str) -> tuple[str, ...]:
    return tuple(
        entry
        for entry in _production_direct_apt_entries(source)
        if entry.partition("=")[0] in {"tini", "curl", "bubblewrap", "chromium"}
    )


def test_production_dockerfile_includes_linux_docker_cli() -> None:
    content = DOCKERFILE.read_text(encoding="utf-8")
    assert "FROM docker:29.10.1-cli AS dockercli" in content
    assert "COPY --from=dockercli /usr/local/bin/docker /usr/local/bin/docker" in content


def test_production_dockerfile_pins_approved_direct_security_packages() -> None:
    # Given
    content = DOCKERFILE.read_text(encoding="utf-8")

    # When
    direct_pins = _production_direct_pins(content)

    # Then
    assert direct_pins == APPROVED_DIRECT_PINS


@pytest.mark.parametrize(("needle", "replacement", "regression"), REGRESSION_CASES)
def test_production_dockerfile_rejects_direct_package_pin_regressions(
    needle: str, replacement: str, regression: str
) -> None:
    # Given
    source = DOCKERFILE.read_text(encoding="utf-8")
    candidate = source.replace(needle, replacement, 1)
    assert candidate != source, regression

    # When
    direct_pins = _production_direct_pins(candidate)

    # Then
    assert direct_pins != APPROVED_DIRECT_PINS, regression


EXCLUDED_INPUTS: Final = (
    ".env",
    ".env.production",
    ".venv/bin/python",
    ".docker-data/agents/customer.txt",
    ".coverage",
    ".pytest_cache/cache",
    ".ruff_cache/cache",
    "__pycache__/app.pyc",
    "maraclaw.egg-info/PKG-INFO",
)
# Each bridge stage runs its own locked npm ci and then copies the context on top of it, so the host's node_modules (with
# platform-specific binaries such as sharp's) and dist must stay out of the context. These are anchored at the context root.
EXCLUDED_BRIDGE_OUTPUTS: Final = (
    "connectors/whatsapp/node_modules",
    "connectors/whatsapp/dist",
    "connectors/zalo_personal/node_modules",
    "connectors/zalo_personal/dist",
    "connectors/zalo_bot/node_modules",
    "connectors/zalo_bot/dist",
)
REQUIRED_INPUTS: Final = (
    "app/main.py",
    "VERSION",
    "agent_template/SOUL.md",
    "agent_templates/role.yaml",
    "entrypoint.sh",
    "pyproject.toml",
    "uv.lock",
    "scripts/verify_docling.py",
    "scripts/fetch_docling_models.py",
    "scripts/schema_baseline.sql",
    "tests/fixtures/documents/supported.docx",
    "tests/fixtures/documents/supported.pdf",
    "docker/openclaw/entrypoint.sh",
    "connectors/zalo_personal/package.json",
    "connectors/zalo_personal/package-lock.json",
    "connectors/zalo_personal/src/bridge.ts",
    "connectors/zalo_bot/package.json",
    "connectors/zalo_bot/package-lock.json",
    "connectors/zalo_bot/src/bridge.ts",
    "connectors/zalo_bot/vendor/zalo-bot-js/LICENSE",
    "connectors/zalo_bot/vendor/zalo-bot-js/src/index.ts",
    "connectors/zalo_bot/vendor/zalo-bot-js/tsconfig.json",
)


def _dependency_run(source: str) -> str:
    deps = source.partition(PRODUCTION_STAGE)[0].replace("\\\n", " ")
    return next(
        line.removeprefix("RUN ") for line in deps.splitlines() if line.startswith("RUN ") and "pip install" in line
    )


def _assert_locked_dependencies(source: str) -> None:
    deps, _, production = source.partition(PRODUCTION_STAGE)
    assert "libc6-dev=2.41-12+deb13u5" in deps
    assert "g++=4:14.2.0-1" in deps
    copies = [shlex.split(line) for line in deps.splitlines() if line.startswith("COPY ")]
    assert ["COPY", "pyproject.toml", "uv.lock", "./"] in copies
    run = _dependency_run(source)
    commands = [
        shlex.split(command.strip())
        for command in re.findall(r"(?:pip install|uv export|uv pip install|rm -f)\s+[^&]+", run)
    ]
    bootstrap, export, install, cleanup = commands
    assert bootstrap[:2] == ["pip", "install"]
    assert {"--no-cache-dir", "uv==0.13.13"} <= set(bootstrap)
    assert export[:2] == ["uv", "export"]
    assert {"--locked", "--no-dev", "--no-emit-project"} <= set(export)
    assert export[export.index("--format") + 1] == "requirements.txt"
    requirements = export[export.index("--output-file") + 1]
    assert install[:3] == ["uv", "pip", "install"]
    assert {"--system", "--no-cache", "--require-hashes"} <= set(install)
    assert install[install.index("-r") + 1] == requirements
    assert "--extra-index-url" in install
    assert install[install.index("--extra-index-url") + 1] == "${MARACLAW_TORCH_INDEX_URL:-" + TORCH_CPU_INDEX + "}"
    assert "--index-strategy" in install
    assert install[install.index("--index-strategy") + 1] == "unsafe-best-match"
    assert cleanup == ["rm", "-f", requirements]
    assert not {"--extra", "--all-extras", "--only-dev", "--all-groups", "--group", "--no-hashes"} & set(export)
    assert not {"--index-url", "--trusted-host", "--extra-index-url", "--index-strategy", "$@"} & set(export)
    for path in ("/usr/local/lib/python3.15/site-packages/", "/usr/local/bin/"):
        assert f"COPY --from=deps {path} {path}" in production
    assert "COPY --chown=maraclaw:maraclaw . ." in production
    assert "RUN python /app/scripts/verify_docling.py" in production
    # Execute only this RUN with command stubs: capture argv, never install or remove files.
    stubs = "\n".join(
        f"{name}() {{ printf '{name}'; printf '\\t%s' \"$@\"; printf '\\n'; }}" for name in ("pip", "uv", "rm")
    )
    mirrors = (
        (None, None),
        ("https://mirror.example/simple", None),
        (None, "mirror.example"),
        ("", ""),
        ("https://mirror.example/simple", ""),
        ("", "mirror.example"),
        ("https://mirror.example/simple", "mirror.example"),
    )
    for (index, host), torch in itertools.product(mirrors, (None, "", "https://torch.example/whl/cpu")):
        result = subprocess.run(
            ["/bin/sh"],
            input=f"{stubs}\n{run}",
            check=True,
            capture_output=True,
            text=True,
            env={
                name: value
                for name, value in (
                    ("MARACLAW_PIP_INDEX_URL", index),
                    ("MARACLAW_PIP_TRUSTED_HOST", host),
                    ("MARACLAW_TORCH_INDEX_URL", torch),
                )
                if value is not None
            },
        )
        observed = [line.split("\t") for line in result.stdout.splitlines()]
        assert len(observed) == 4
        expected = (["--index-url", index] if index not in (None, "") else []) + (
            ["--trusted-host", host] if host not in (None, "") else []
        )
        assert observed[0] == ["pip", "install", "--no-cache-dir", *expected, "uv==0.13.13"]
        assert observed[1] == export
        assert observed[2] == [
            "uv",
            "pip",
            "install",
            "--system",
            "--no-cache",
            "--require-hashes",
            *expected,
            "--extra-index-url",
            torch or TORCH_CPU_INDEX,
            "--index-strategy",
            "unsafe-best-match",
            "-r",
            requirements,
        ]
        assert observed[3] == cleanup


def _ignored(source: str, filename: str) -> bool:
    """Bounded relative-glob policy model, not a general Docker pattern implementation.

    Supports recursive **, ancestor directory exclusion, and ordered ! negations.
    Escapes, Docker preprocessing, and symlinks are outside this test's scope.
    """
    path = PurePosixPath(filename)
    ignored = False
    for line in source.splitlines():
        pattern = line.strip()
        if not pattern or pattern.startswith("#"):
            continue
        include = pattern.startswith("!")
        glob = pattern.removeprefix("!").strip("/")
        if any(candidate.full_match(glob) for candidate in (path, *path.parents[:-1])):
            ignored = not include
    return ignored


def _assert_context_policy(source: str) -> None:
    for prefix in ("", "nested/deeper/"):
        for filename in EXCLUDED_INPUTS:
            assert _ignored(source, prefix + filename), prefix + filename
    for directory in EXCLUDED_BRIDGE_OUTPUTS:
        assert _ignored(source, directory), directory
    for filename in REQUIRED_INPUTS:
        assert not _ignored(source, filename), filename


def test_dependencies_are_locked_system_installs() -> None:
    # Given / When / Then
    _assert_locked_dependencies(DOCKERFILE.read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    ("needle", "replacement"),
    [
        ("libc6-dev=2.41-12+deb13u5", ""),
        ("g++=4:14.2.0-1", ""),
        ("COPY pyproject.toml uv.lock ./", "COPY pyproject.toml ./"),
        ("--locked", "--frozen"),
        ("--system", ""),
        ("--no-dev", "--only-dev"),
        ("--no-dev", "--no-dev --extra dev"),
        ("--no-dev", "--no-dev --all-extras"),
        ("uv==0.13.13", "uv"),
        ("--require-hashes", ""),
        ('--extra-index-url "${MARACLAW_TORCH_INDEX_URL:-https://download.pytorch.org/whl/cpu}"', ""),
        ("--index-strategy unsafe-best-match", ""),
        ("--index-strategy unsafe-best-match", "--index-strategy first-index"),
        ('--no-cache-dir "$@"', "--no-cache-dir"),
        ('--require-hashes "$@"', "--require-hashes"),
        ('--index-url "$MARACLAW_PIP_INDEX_URL"', ""),
        ('--trusted-host "$MARACLAW_PIP_TRUSTED_HOST"', ""),
        (
            "--output-file /tmp/requirements.txt",
            '--index-url "$MARACLAW_PIP_INDEX_URL" --output-file /tmp/requirements.txt',
        ),
        ("rm -f /tmp/requirements.txt", "rm -f /tmp/unrelated.txt"),
    ],
)
def test_dependencies_reject_policy_mutations(needle: str, replacement: str) -> None:
    # Given
    source = DOCKERFILE.read_text(encoding="utf-8")
    candidate = source.replace(needle, replacement, 1)
    assert candidate != source
    # When / Then
    with pytest.raises(AssertionError):
        _assert_locked_dependencies(candidate)


def _stage(source: str, header: str) -> str:
    return source.partition(header)[2].partition("\nFROM ")[0]


def _production_environment(production: str) -> dict[str, str]:
    return {
        name: value
        for line in production.replace("\\\n", " ").splitlines()
        if line.startswith("ENV ")
        for name, _, value in (token.partition("=") for token in shlex.split(line.removeprefix("ENV ")))
    }


def _assert_unbuffered_logs(source: str) -> None:
    assert _production_environment(_stage(source, PRODUCTION_STAGE)).get("PYTHONUNBUFFERED") == "1"


def test_production_image_does_not_buffer_the_log_stream() -> None:
    # Given / When / Then
    _assert_unbuffered_logs(DOCKERFILE.read_text(encoding="utf-8"))


def test_unbuffered_logs_reject_policy_mutation() -> None:
    # Given
    source = DOCKERFILE.read_text(encoding="utf-8")
    candidate = source.replace("ENV PYTHONUNBUFFERED=1\n", "", 1)
    assert candidate != source
    # When / Then
    with pytest.raises(AssertionError):
        _assert_unbuffered_logs(candidate)


def _assert_model_weights(source: str) -> None:
    models = _stage(source, MODELS_STAGE)
    production = _stage(source, PRODUCTION_STAGE)
    assert "ARG HF_ENDPOINT" in models
    assert f"COPY scripts/fetch_docling_models.py {FETCH_SCRIPT}" in models
    weights_copy = f"COPY --from=models --chown=maraclaw:maraclaw {MODEL_WEIGHTS} {MODEL_WEIGHTS}"
    assert weights_copy in production
    assert {"DOCLING_ARTIFACTS_PATH": MODEL_WEIGHTS, "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1"}.items() <= (
        _production_environment(production).items()
    )
    # The build-time proof runs with the weights and the offline switches already in place.
    verify = production.index("RUN python /app/scripts/verify_docling.py")
    assert production.index(weights_copy) < verify
    assert production.index("ENV DOCLING_ARTIFACTS_PATH") < verify
    run = next(
        line.removeprefix("RUN ") for line in models.replace("\\\n", " ").splitlines() if line.startswith("RUN ")
    )
    stubs = "\n".join(
        f"{name}() {{ printf '{name}'; printf '\\t%s' \"$@\"; printf '\\t%s\\n' \"${{HF_ENDPOINT-unset}}\"; }}"
        for name in ("python", "rm")
    )
    for endpoint in (None, "", "https://hf-mirror.example"):
        result = subprocess.run(
            ["/bin/sh"],
            input=f"{stubs}\n{run}",
            check=True,
            capture_output=True,
            text=True,
            env={} if endpoint is None else {"HF_ENDPOINT": endpoint},
        )
        # An empty HF_ENDPOINT build arg must not reach huggingface_hub as an endpoint.
        seen = endpoint or "unset"
        assert [line.split("\t") for line in result.stdout.splitlines()] == [
            ["python", FETCH_SCRIPT, MODEL_WEIGHTS, seen],
            ["rm", "-f", FETCH_SCRIPT, seen],
        ]


def test_model_weights_are_baked_for_offline_parsing() -> None:
    # Given / When / Then
    _assert_model_weights(DOCKERFILE.read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    ("needle", "replacement"),
    [
        ("HF_HUB_OFFLINE=1", "HF_HUB_OFFLINE=0"),
        ("TRANSFORMERS_OFFLINE=1", "TRANSFORMERS_OFFLINE=0"),
        ("DOCLING_ARTIFACTS_PATH=/opt/docling-models", "DOCLING_ARTIFACTS_PATH=/models"),
        ("COPY --from=models --chown=maraclaw:maraclaw", "COPY --from=models"),
        ("ARG HF_ENDPOINT\n", ""),
        ('if [ -z "${HF_ENDPOINT:-}" ]; then unset HF_ENDPOINT; fi; ', ""),
        ("python /tmp/fetch_docling_models.py /opt/docling-models", "python /tmp/fetch_docling_models.py /opt/other"),
    ],
)
def test_model_weights_reject_policy_mutations(needle: str, replacement: str) -> None:
    # Given
    source = DOCKERFILE.read_text(encoding="utf-8")
    candidate = source.replace(needle, replacement, 1)
    assert candidate != source
    # When / Then
    with pytest.raises(AssertionError):
        _assert_model_weights(candidate)


def test_fetched_models_are_the_ones_docling_loads_at_pinned_commits(tmp_path: Path) -> None:
    # Given the options of the standard PDF pipeline as the adapter builds them, and the model of the OCR pipeline
    from docling.datamodel.pipeline_options import (
        LayoutObjectDetectionOptions,
        PdfPipelineOptions,
        RapidOcrOptions,
        TableFormerMode,
        TableStructureOptions,
    )
    from docling.models.stages.ocr.rapid_ocr_model import RapidOcrModel, _rapidocr_artifacts, _resolve_rapidocr
    from docling.models.stages.table_structure.table_structure_model import TableStructureModel
    from rapidocr.utils.typings import EngineType

    parse_options = ParseOptions(
        cpus=1, artifacts_path=str(tmp_path), document_timeout_seconds=1.0, max_pages=1, max_file_bytes=1
    )
    option = _format_option(DocumentType.PDF, parse_options)
    assert option is not None
    pipeline = option.pipeline_options
    assert isinstance(pipeline, PdfPipelineOptions)
    layout = pipeline.layout_options
    assert isinstance(layout, LayoutObjectDetectionOptions)
    assert pipeline.do_table_structure
    assert isinstance(pipeline.table_structure_options, TableStructureOptions)
    assert pipeline.table_structure_options.mode == TableFormerMode.ACCURATE
    # Then the fetch script downloads exactly those repositories, each at a full commit SHA, never a moving ref.
    table_directory = TableStructureModel._model_repo_folder
    vlm = _ocr_options()
    assert {model.directory for model in MODELS} == {
        layout.model_spec.repo_id.replace("/", "--"),
        table_directory,
        vlm.model_spec.get_repo_id(vlm.engine_options.engine_type).replace("/", "--"),
    }
    assert all(re.fullmatch(r"[0-9a-f]{40}", model.revision) for model in MODELS)
    # And the TableFormer files are the accurate set docling reads, each with a sha256.
    table_model = next(model for model in MODELS if model.directory == table_directory)
    accurate = f"{TableStructureModel._model_path}/accurate"
    assert {file.path for file in table_model.files} == {
        f"{accurate}/tableformer_accurate.safetensors",
        f"{accurate}/tm_config.json",
    }
    # And the RapidOCR files are the checkpoints and URLs docling resolves for the backend, language and size in use.
    ocr = pipeline.ocr_options
    assert pipeline.do_ocr
    assert isinstance(ocr, RapidOcrOptions)
    resolved = _resolve_rapidocr(ocr.lang[0], ocr.backend)
    assert resolved.ppocr_version is not None
    assert resolved.rapidocr_code is not None
    root = Path(RapidOcrModel._model_repo_folder)
    artifacts = _rapidocr_artifacts(
        root,
        EngineType(ocr.backend),
        resolved.ppocr_version,
        resolved.rapidocr_code,
        model_size=ocr.model_size,
    )
    assert RapidOcrModel._model_repo_folder == RAPIDOCR_DIRECTORY
    assert {file.path: file.url for file in RAPIDOCR_FILES} == {
        str(destination.relative_to(root)): url
        for artifact in artifacts.values()
        for destination, url in artifact.files.items()
    }
    assert all(file.url.startswith("https://") for file in RAPIDOCR_FILES)
    assert all(re.fullmatch(r"[0-9a-f]{64}", file.sha256) for file in (*table_model.files, *RAPIDOCR_FILES))
    assert (*(model.directory for model in MODELS), RAPIDOCR_DIRECTORY) == WEIGHT_DIRECTORIES


def test_context_excludes_local_inputs_and_preserves_runtime_inputs() -> None:
    # Given / When / Then
    _assert_context_policy(DOCKERFILE.with_name(".dockerignore").read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    "pattern",
    [
        ".env",
        ".env.*",
        ".venv",
        ".docker-data",
        ".coverage",
        ".pytest_cache",
        ".ruff_cache",
        "__pycache__",
        "*.egg-info",
    ],
)
def test_context_rejects_missing_exclusions(pattern: str) -> None:
    # Given
    source = DOCKERFILE.with_name(".dockerignore").read_text(encoding="utf-8")
    candidate = source.replace(f"**/{pattern}\n", "", 1)
    assert candidate != source
    # When / Then
    with pytest.raises(AssertionError):
        _assert_context_policy(candidate)


@pytest.mark.parametrize("pattern", EXCLUDED_BRIDGE_OUTPUTS)
def test_context_rejects_missing_bridge_exclusions(pattern: str) -> None:
    # Given
    source = DOCKERFILE.with_name(".dockerignore").read_text(encoding="utf-8")
    candidate = source.replace(f"{pattern}\n", "", 1)
    assert candidate != source
    # When / Then
    with pytest.raises(AssertionError):
        _assert_context_policy(candidate)


@pytest.mark.parametrize("pattern", [*REQUIRED_INPUTS, "tests/", "scripts/", "**/supported.docx", "!.env"])
def test_context_rejects_unsafe_policy_additions(pattern: str) -> None:
    # Given
    source = DOCKERFILE.with_name(".dockerignore").read_text(encoding="utf-8")
    # When / Then
    with pytest.raises(AssertionError):
        _assert_context_policy(f"{source}\n{pattern}\n")


def _healthcheck(source: str) -> str:
    instruction = source.partition("\nHEALTHCHECK ")[2].partition("\n\n")[0]
    return " ".join(line.strip().removesuffix("\\").strip() for line in instruction.splitlines())


def test_healthcheck_targets_liveness_with_a_start_period_covering_startup() -> None:
    # Given the production healthcheck instruction.
    healthcheck = _healthcheck(DOCKERFILE.read_text(encoding="utf-8"))
    options = {name: int(value) for name, value in re.findall(r"--([a-z-]+)=(\d+)s?", healthcheck)}
    # Then it probes the liveness route, never the dependency-bound routes.
    assert "curl -f http://localhost:8000/api/live" in healthcheck
    assert "/api/ready" not in healthcheck
    assert "/api/health" not in healthcheck
    # And failures during connector setup are not counted: the start period outlasts the retries window.
    assert options["start-period"] >= 60
    assert options["timeout"] < options["interval"]
