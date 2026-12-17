import hashlib
import itertools
import json
import re
import shlex
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Callable, Generator
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import Any, Final

import httpx
import pytest
import yaml
from scripts.fetch_docling_models import MODELS, RAPIDOCR_DIRECTORY, RAPIDOCR_FILES, WEIGHT_DIRECTORIES

from app.core.domain.documents import DocumentType
from app.services.document_parser.docling_adapter import ParseOptions, _format_option, _ocr_options
from scripts import fetch_docling_models

DOCKERFILE: Final = Path(__file__).resolve().parents[1] / "Dockerfile"
PRODUCTION_STAGE: Final = "FROM python:3.15.3-slim-trixie AS production"
DEPS_STAGE: Final = "FROM python:3.15.3-slim-trixie AS deps"
FETCH_STAGE: Final = "FROM deps AS docling-fetch"
WEIGHTS_STAGE: Final = "FROM scratch AS docling-models"
MODEL_WEIGHTS: Final = "/opt/docling-models"
# Beside /app/uv.lock (the deps stage's copy), which the script reads the locked docling version from.
FETCH_SCRIPT: Final = "/app/scripts/fetch_docling_models.py"
WEIGHTS_COPY: Final = f"COPY --from=docling-models --chown=maraclaw:maraclaw / {MODEL_WEIGHTS}"
HF_TOKEN_SECRET: Final = "--mount=type=secret,id=hf_token,env=HF_TOKEN"
TORCH_CPU_INDEX: Final = "https://download.pytorch.org/whl/cpu"
APT_INSTALL: Final = "apt-get install -y --no-install-recommends"
APPROVED_DIRECT_PINS: Final = (
    "tini=0.19.0-3+b8",
    "curl=8.14.1-2+deb13u7",
    "bubblewrap=0.12.0-1~deb13u1",
    "chromium=156.0.8078.149-1~deb13u1",
)
REGRESSION_CASES: Final = (
    ("ARG TINI_VERSION=0.19.0-3+b8", "ARG TINI_VERSION=0.19.0-3+b7", "stale tini pin"),
    ("curl=8.14.1-2+deb13u7", "curl=8.14.1-2+deb13u5", "stale curl pin"),
    ("bubblewrap=0.12.0-1~deb13u1", "bubblewrap=0.11.0-2+deb13u1", "stale bubblewrap pin"),
    ("chromium=156.0.8078.149-1~deb13u1", "chromium=156.0.8078.129-1~deb13u1", "stale Chromium pin"),
    ("curl=8.14.1-2+deb13u7", "", "missing curl direct entry"),
    ("curl=8.14.1-2+deb13u7", "curl", "unpinned curl direct entry"),
    (
        "curl=8.14.1-2+deb13u7",
        f"{APPROVED_DIRECT_PINS[1]} {chr(92)}{chr(10)}        {APPROVED_DIRECT_PINS[1]}",
        "duplicate curl direct entry",
    ),
    (
        "chromium=156.0.8078.149-1~deb13u1",
        "chromium=156.0.8078.149-1",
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
    assert "FROM docker:29.10.2-cli AS dockercli" in content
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
    assert "libc6-dev=2.41-12+deb13u6" in deps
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
    assert {"--no-cache-dir", "uv==0.13.16"} <= set(bootstrap)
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
        assert observed[0] == ["pip", "install", "--no-cache-dir", *expected, "uv==0.13.16"]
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
        ("libc6-dev=2.41-12+deb13u6", ""),
        ("g++=4:14.2.0-1", ""),
        ("COPY pyproject.toml uv.lock ./", "COPY pyproject.toml ./"),
        ("--locked", "--frozen"),
        ("--system", ""),
        ("--no-dev", "--only-dev"),
        ("--no-dev", "--no-dev --extra dev"),
        ("--no-dev", "--no-dev --all-extras"),
        ("uv==0.13.16", "uv"),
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


def _instructions(stage: str) -> list[str]:
    """The instructions of one stage, each on one line, without comments."""
    return [line for line in stage.replace("\\\n", " ").splitlines() if line.strip() and not line.startswith("#")]


def _assert_model_weights(source: str) -> None:
    fetch = _stage(source, FETCH_STAGE)
    production = _stage(source, PRODUCTION_STAGE)
    # The weights stage is the fetched directory and nothing else, so `--build-context docling-models=DIR` replaces it
    # whole: the fetch stage, and the dependency stage it descends from, then stay out of the build.
    assert _instructions(_stage(source, WEIGHTS_STAGE)) == [f"COPY --from=docling-fetch {MODEL_WEIGHTS} /"]
    assert source.count("--from=docling-fetch") == 1
    # Production takes the weights from that stage alone, ahead of the dependency copy, so a dependency change leaves the
    # weights layer alone.
    assert WEIGHTS_COPY in production
    assert production.index(WEIGHTS_COPY) < production.index("COPY --from=deps ")
    assert {"DOCLING_ARTIFACTS_PATH": MODEL_WEIGHTS, "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1"}.items() <= (
        _production_environment(production).items()
    )
    # The build-time proof runs with the weights and the offline switches already in place.
    verify = production.index("RUN python /app/scripts/verify_docling.py")
    assert production.index(WEIGHTS_COPY) < verify
    assert production.index("ENV DOCLING_ARTIFACTS_PATH") < verify
    # The fetch runs beside the lock the deps stage copied to /app.
    assert "WORKDIR /app" in _stage(source, DEPS_STAGE)
    assert "ARG HF_ENDPOINT" in fetch
    assert f"COPY scripts/fetch_docling_models.py {FETCH_SCRIPT}" in fetch
    # HF_TOKEN reaches that one step as a secret mount, never as a build argument.
    assert [line for line in source.splitlines() if "HF_TOKEN" in line and not line.startswith("#")] == [
        f"RUN {HF_TOKEN_SECRET} \\"
    ]
    runs = [line for line in _instructions(fetch) if line.startswith("RUN ")]
    assert len(runs) == 1
    assert runs[0].startswith(f"RUN {HF_TOKEN_SECRET} ")
    run = runs[0].removeprefix(f"RUN {HF_TOKEN_SECRET} ")
    stubs = "python() { printf 'python'; printf '\\t%s' \"$@\"; printf '\\t%s\\n' \"${HF_ENDPOINT-unset}\"; }"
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
            ["python", FETCH_SCRIPT, MODEL_WEIGHTS, seen]
        ]


def test_model_weights_are_baked_for_offline_parsing() -> None:
    # Given / When / Then
    _assert_model_weights(DOCKERFILE.read_text(encoding="utf-8"))


DOCKERCLI_COPY: Final = "COPY --from=dockercli /usr/local/bin/docker /usr/local/bin/docker"
WEIGHT_STAGE_MUTATIONS: Final = {
    "online hub": (("HF_HUB_OFFLINE=1", "HF_HUB_OFFLINE=0"),),
    "online transformers": (("TRANSFORMERS_OFFLINE=1", "TRANSFORMERS_OFFLINE=0"),),
    "weights elsewhere": (("DOCLING_ARTIFACTS_PATH=/opt/docling-models", "DOCLING_ARTIFACTS_PATH=/models"),),
    "root-owned weights": ((WEIGHTS_COPY, f"COPY --from=docling-models / {MODEL_WEIGHTS}"),),
    "weights stage on the dependencies": ((WEIGHTS_STAGE, "FROM deps AS docling-models"),),
    "weights stage does more": (
        (f"COPY --from=docling-fetch {MODEL_WEIGHTS} /", f"COPY --from=docling-fetch {MODEL_WEIGHTS} /\nUSER nobody"),
    ),
    "production bypasses the weights stage": (
        (WEIGHTS_COPY, f"COPY --from=docling-fetch --chown=maraclaw:maraclaw {MODEL_WEIGHTS} {MODEL_WEIGHTS}"),
    ),
    "weights copied after the dependencies": (
        (f"{WEIGHTS_COPY}\n", ""),
        (f"{DOCKERCLI_COPY}\n", f"{DOCKERCLI_COPY}\n{WEIGHTS_COPY}\n"),
    ),
    "no mirror argument": (("ARG HF_ENDPOINT\n", ""),),
    "empty mirror passed on": (('if [ -z "${HF_ENDPOINT:-}" ]; then unset HF_ENDPOINT; fi; ', ""),),
    "fetched elsewhere": ((f"{FETCH_SCRIPT} {MODEL_WEIGHTS}", f"{FETCH_SCRIPT} /opt/other"),),
    "script away from the lock": (
        (f"COPY scripts/fetch_docling_models.py {FETCH_SCRIPT}", "COPY scripts/fetch_docling_models.py /tmp/"),
    ),
    "token as a build argument": (("ARG HF_ENDPOINT\n", "ARG HF_ENDPOINT\nARG HF_TOKEN\n"),),
    "token without the secret mount": ((f"RUN {HF_TOKEN_SECRET} \\\n    ", "RUN "),),
}


@pytest.mark.parametrize("replacements", WEIGHT_STAGE_MUTATIONS.values(), ids=WEIGHT_STAGE_MUTATIONS.keys())
def test_model_weights_reject_policy_mutations(replacements: tuple[tuple[str, str], ...]) -> None:
    # Given
    source = DOCKERFILE.read_text(encoding="utf-8")
    candidate = source
    for needle, replacement in replacements:
        mutated = candidate.replace(needle, replacement, 1)
        assert mutated != candidate
        candidate = mutated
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


FETCH_SCRIPT_SOURCE: Final = DOCKERFILE.parent / "scripts" / "fetch_docling_models.py"
UV_LOCK: Final = DOCKERFILE.parent / "uv.lock"
MANIFEST: Final = "docling-weights.json"
HUGGING_FACE: Final = "https://huggingface.co"
TABLEFORMER_WEIGHTS: Final = (
    "docling-project--docling-models/model_artifacts/tableformer/accurate/tableformer_accurate.safetensors"
)
GRANITE_WEIGHTS: Final = "ibm-granite--granite-docling-v2-500m/model.safetensors"
RAPIDOCR_DICTIONARY: Final = "RapidOcr/ppocrv6_dict.txt"


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _locked_docling() -> str:
    lock = tomllib.loads(UV_LOCK.read_text(encoding="utf-8"))
    return next(package["version"] for package in lock["package"] if package["name"] == "docling")


@dataclass
class FakeSources:
    """Small bodies served at the pinned URLs and fake snapshots, plus what the fetch asked for."""

    bodies: dict[str, bytes]
    requested: list[str] = field(default_factory=list[str])
    snapshots: list[tuple[str, str | None]] = field(default_factory=list[tuple[str, str | None]])


@pytest.fixture
def fake_sources(monkeypatch: pytest.MonkeyPatch) -> FakeSources:
    """Run the real fetch against small files: the same repositories, paths and URLs, pinned to these bodies' sha256."""
    from docling.models.utils import hf_model_download

    monkeypatch.delenv("HF_ENDPOINT", raising=False)
    bodies: dict[str, bytes] = {}
    models: list[fetch_docling_models.PinnedModel] = []
    for model in fetch_docling_models.MODELS:
        files: list[fetch_docling_models.PinnedFile] = []
        for file in model.files:
            body = f"{model.repo_id} {file.path}".encode()
            bodies[f"{HUGGING_FACE}/{model.repo_id}/resolve/{model.revision}/{file.path}"] = body
            files.append(replace(file, sha256=_sha256(body)))
        models.append(replace(model, files=tuple(files)))
    rapidocr: list[fetch_docling_models.PinnedFile] = []
    for file in fetch_docling_models.RAPIDOCR_FILES:
        body = f"rapidocr {file.path}".encode()
        bodies[file.url] = body
        rapidocr.append(replace(file, sha256=_sha256(body)))
    monkeypatch.setattr(fetch_docling_models, "MODELS", tuple(models))
    monkeypatch.setattr(fetch_docling_models, "RAPIDOCR_FILES", tuple(rapidocr))
    sources = FakeSources(bodies)

    def handler(request: httpx.Request) -> httpx.Response:
        sources.requested.append(str(request.url))
        body = sources.bodies.get(str(request.url))
        return httpx.Response(404) if body is None else httpx.Response(200, content=body)

    @contextmanager
    def stream(method: str, url: str, **_: object) -> Generator[httpx.Response]:
        with httpx.Client(transport=httpx.MockTransport(handler)) as client, client.stream(method, url) as response:
            yield response

    def download_hf_model(repo_id: str, local_dir: Path, revision: str | None = None, **options: object) -> Path:
        sources.snapshots.append((repo_id, revision))
        for name in ("config.json", "model.safetensors", "assets/card.png"):
            target = local_dir / name
            target.parent.mkdir(parents=True, exist_ok=True)
            _ = target.write_bytes(f"{repo_id} {name}".encode())
        # huggingface_hub's local_dir bookkeeping: locks and per-download metadata, not weights.
        bookkeeping = local_dir / ".cache" / "huggingface" / "download"
        bookkeeping.mkdir(parents=True, exist_ok=True)
        _ = (bookkeeping / "model.safetensors.lock").write_bytes(b"")
        _ = (bookkeeping / "model.safetensors.metadata").write_text(f"{revision}\n{len(sources.snapshots)}\n")
        return local_dir

    monkeypatch.setattr(httpx, "stream", stream)
    monkeypatch.setattr(hf_model_download, "download_hf_model", download_hf_model)
    return sources


def _run_fetch_script(monkeypatch: pytest.MonkeyPatch, *args: str) -> int:
    monkeypatch.setattr(sys, "argv", [str(FETCH_SCRIPT_SOURCE), *args])
    return fetch_docling_models.main()


def _present_files(directory: Path) -> dict[str, dict[str, object]]:
    return {
        path.relative_to(directory).as_posix(): {"sha256": _sha256(path.read_bytes()), "size": path.stat().st_size}
        for path in directory.rglob("*")
        if path.is_file() and path != directory / MANIFEST
    }


def test_fetch_seals_every_file_it_leaves_with_the_locked_parser_and_the_pins(
    fake_sources: FakeSources, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Given / When the fetch fills an empty destination
    destination = tmp_path / "weights"
    assert _run_fetch_script(monkeypatch, str(destination)) == 0

    # Then the snapshots were taken at their pinned revisions
    models = fetch_docling_models.MODELS
    assert fake_sources.snapshots == [(model.repo_id, model.revision) for model in models if not model.files]
    # And the artifact carries a manifest: the locked parser and every pin as its identity, and every file it holds
    assert (destination / MANIFEST).is_file(), "the fetch sealed no manifest"
    manifest = json.loads((destination / MANIFEST).read_text(encoding="utf-8"))
    assert manifest["identity"] == {
        "format": 1,
        "docling": _locked_docling(),
        "models": [
            {
                "repo_id": model.repo_id,
                "revision": model.revision,
                "files": {file.path: file.sha256 for file in model.files},
            }
            for model in models
        ],
        "rapidocr": {
            file.path: {"url": file.url, "sha256": file.sha256} for file in fetch_docling_models.RAPIDOCR_FILES
        },
    }
    assert manifest["files"] == _present_files(destination)
    assert all(any(path.startswith(f"{name}/") for path in manifest["files"]) for name in WEIGHT_DIRECTORIES)
    # And huggingface_hub's bookkeeping is gone, so the same pins seal byte-identical artifacts
    assert not list(destination.rglob(".cache"))
    again = tmp_path / "again"
    assert _run_fetch_script(monkeypatch, str(again)) == 0
    assert (again / MANIFEST).read_bytes() == (destination / MANIFEST).read_bytes()
    # And the check accepts what the fetch sealed
    assert _run_fetch_script(monkeypatch, "--check", str(destination)) == 0


@pytest.mark.parametrize("pinned", ["tableformer", "rapidocr"])
def test_fetch_refuses_a_download_off_its_pinned_sha256_and_leaves_no_seal(
    fake_sources: FakeSources, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, pinned: str
) -> None:
    # Given a sealed artifact that lost one pinned file, and a source that now serves other bytes for it
    destination = tmp_path / "weights"
    assert _run_fetch_script(monkeypatch, str(destination)) == 0
    assert (destination / MANIFEST).is_file(), "the fetch sealed no manifest"
    if pinned == "tableformer":
        model = next(model for model in fetch_docling_models.MODELS if model.files)
        url = f"{HUGGING_FACE}/{model.repo_id}/resolve/{model.revision}/{model.files[0].path}"
        target = destination / model.directory / model.files[0].path
    else:
        file = fetch_docling_models.RAPIDOCR_FILES[0]
        url, target = file.url, destination / RAPIDOCR_DIRECTORY / file.path
    target.unlink()
    fake_sources.bodies[url] = b"tampered"
    fake_sources.requested.clear()

    # When the fetch runs again
    with pytest.raises(ValueError, match="sha256"):
        _ = _run_fetch_script(monkeypatch, str(destination))

    # Then it asked for the file, kept none of the bad bytes, and took the old seal away with them
    assert url in fake_sources.requested
    assert not target.exists()
    assert not target.with_name(f"{target.name}.part").exists()
    assert not (destination / MANIFEST).exists()


def _truncate(path: Path) -> None:
    _ = path.write_bytes(path.read_bytes()[: path.stat().st_size // 2])


def _add_file(path: Path) -> None:
    _ = path.write_bytes(b"left over from an older pin")


def _flip_first_byte(path: Path) -> None:
    data = bytearray(path.read_bytes())
    data[0] ^= 0xFF
    _ = path.write_bytes(bytes(data))


def _lock_with_docling(monkeypatch: pytest.MonkeyPatch, directory: Path, version: str) -> None:
    locked = _locked_docling()
    entry = f'name = "docling"\nversion = "{locked}"\n'
    text = UV_LOCK.read_text(encoding="utf-8")
    assert entry in text
    lock = directory / "uv.lock"
    _ = lock.write_text(text.replace(entry, f'name = "docling"\nversion = "{version}"\n', 1), encoding="utf-8")
    monkeypatch.setattr(fetch_docling_models, "LOCK_FILE", lock)


def _move_model_pin(monkeypatch: pytest.MonkeyPatch, repo_suffix: str) -> None:
    moved = tuple(
        replace(model, revision="0" * 40) if model.repo_id.endswith(repo_suffix) else model
        for model in fetch_docling_models.MODELS
    )
    monkeypatch.setattr(fetch_docling_models, "MODELS", moved)


def _move_rapidocr_url(monkeypatch: pytest.MonkeyPatch) -> None:
    first, *rest = fetch_docling_models.RAPIDOCR_FILES
    moved = (replace(first, url=first.url.replace("v3.10.0", "v3.11.0")), *rest)
    monkeypatch.setattr(fetch_docling_models, "RAPIDOCR_FILES", moved)


def _edit_manifest(destination: Path) -> None:
    recorded = _sha256((destination / GRANITE_WEIGHTS).read_bytes())
    text = (destination / MANIFEST).read_text(encoding="utf-8")
    assert recorded in text
    _ = (destination / MANIFEST).write_text(text.replace(recorded, "0" * 64), encoding="utf-8")


def _reseal_after(destination: Path, damage: Callable[[Path], None]) -> None:
    damage(destination)
    fetch_docling_models.seal_artifact(destination)


type ArtifactDamage = Callable[[Path, pytest.MonkeyPatch, Path], None]
ARTIFACT_DAMAGE: Final[dict[str, ArtifactDamage]] = {
    "truncated snapshot file": lambda weights, _, __: _truncate(weights / GRANITE_WEIGHTS),
    "corrupt pinned file": lambda weights, _, __: _flip_first_byte(weights / TABLEFORMER_WEIGHTS),
    "missing file": lambda weights, _, __: (weights / RAPIDOCR_DICTIONARY).unlink(),
    "missing weight set": lambda weights, _, __: shutil.rmtree(weights / "docling-project--docling-layout-heron"),
    "extra file": lambda weights, _, __: _add_file(weights / RAPIDOCR_DIRECTORY / "stale.pth"),
    "unsealed": lambda weights, _, __: (weights / MANIFEST).unlink(),
    "edited manifest": lambda weights, _, __: _edit_manifest(weights),
    "moved lock": lambda _, monkeypatch, scratch: _lock_with_docling(monkeypatch, scratch, "0.0.1"),
    "moved snapshot pin": lambda _, monkeypatch, __: _move_model_pin(monkeypatch, "granite-docling-v2-500m"),
    "moved file pin": lambda _, monkeypatch, __: _move_model_pin(monkeypatch, "docling-models"),
    "moved RapidOCR url": lambda _, monkeypatch, __: _move_rapidocr_url(monkeypatch),
    "resealed corrupt pinned file": lambda weights, _, __: _reseal_after(
        weights, lambda root: _flip_first_byte(root / RAPIDOCR_DICTIONARY)
    ),
    "resealed without a weight set": lambda weights, _, __: _reseal_after(
        weights, lambda root: shutil.rmtree(root / "ibm-granite--granite-docling-v2-500m")
    ),
}


@pytest.mark.parametrize("damage", ARTIFACT_DAMAGE.values(), ids=ARTIFACT_DAMAGE.keys())
def test_check_refuses_an_artifact_the_pins_and_the_lock_do_not_describe(
    fake_sources: FakeSources, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, damage: ArtifactDamage
) -> None:
    # Given a sealed artifact
    destination = tmp_path / "weights"
    assert _run_fetch_script(monkeypatch, str(destination)) == 0
    assert _run_fetch_script(monkeypatch, "--check", str(destination)) == 0

    # When it is damaged, or the lock or a pin moves on without it
    damage(destination, monkeypatch, tmp_path)

    # Then the check refuses it: a stored copy, or a manifest that matches its own files, is never enough
    assert _run_fetch_script(monkeypatch, "--check", str(destination)) == 1


def _artifact_key(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> str:
    _ = capsys.readouterr()
    assert _run_fetch_script(monkeypatch, "--identity") == 0
    return capsys.readouterr().out.strip()


def test_artifact_key_needs_only_the_standard_library_and_moves_with_the_lock_and_every_pin(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    # Given an interpreter without any installed package, as CI names the artifact before it installs anything
    named = subprocess.run(  # noqa: S603 - the venv interpreter runs this checkout's script.
        [sys.executable, "-I", "-S", str(FETCH_SCRIPT_SOURCE), "--identity"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert named.returncode == 0, named.stderr[-800:]
    key = named.stdout.strip()

    # Then the key names the locked parser and is the one this checkout computes
    assert key.startswith(f"docling-models-{_locked_docling()}-")
    assert _artifact_key(monkeypatch, capsys) == key
    # And the lock and every kind of pin move it
    moves: tuple[Callable[[pytest.MonkeyPatch], None], ...] = (
        lambda patch: _lock_with_docling(patch, tmp_path, "0.0.1"),
        lambda patch: _move_model_pin(patch, "docling-layout-heron"),
        lambda patch: _move_model_pin(patch, "docling-models"),
        lambda patch: _move_rapidocr_url(patch),
        lambda patch: patch.setattr(
            fetch_docling_models,
            "RAPIDOCR_FILES",
            tuple(replace(file, sha256="0" * 64) for file in fetch_docling_models.RAPIDOCR_FILES),
        ),
    )
    moved: set[str] = set()
    for move in moves:
        with monkeypatch.context() as patch:
            move(patch)
            moved.add(_artifact_key(patch, capsys))
    assert len(moved) == len(moves)
    assert key not in moved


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


WORKFLOW: Final = DOCKERFILE.parents[1] / ".github" / "workflows" / "engine-ci.yml"
WEIGHTS_PRODUCER: Final = "docling-weights"
WEIGHTS_CONSUMERS: Final = ("test", "lifecycle-postgres", "image")
WEIGHTS_PATH: Final = "${{ runner.temp }}/docling-models"
ARTIFACT_KEY: Final = "${{ steps.identity.outputs.key }}"
PRODUCED_KEY: Final = "${{ needs.docling-weights.outputs.key }}"
ON_A_MISS: Final = "${{ steps.lookup.outputs.cache-hit != 'true' }}"
CHECK_WEIGHTS: Final = 'uv run --no-sync python scripts/fetch_docling_models.py --check "$RUNNER_TEMP/docling-models"'


def _workflow_jobs() -> dict[str, Any]:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]


def _uses(step: dict[str, Any], action: str) -> bool:
    return str(step.get("uses", "")).startswith(f"{action}@")


def _runs(step: dict[str, Any], text: str) -> bool:
    return text in str(step.get("run", ""))


def _downloads_weights(step: dict[str, Any]) -> bool:
    return _runs(step, "fetch_docling_models.py") and not _runs(step, "--check") and not _runs(step, "--identity")


def _only(steps: list[dict[str, Any]], matches: Callable[[dict[str, Any]], bool]) -> int:
    found = [index for index, step in enumerate(steps) if matches(step)]
    assert len(found) == 1, found
    return found[0]


def _assert_weights_wiring(jobs: dict[str, Any]) -> None:
    # One step of the whole workflow downloads the weights: the producer's.
    assert [name for name, job in jobs.items() for step in job["steps"] if _downloads_weights(step)] == [
        WEIGHTS_PRODUCER
    ]
    producer = jobs[WEIGHTS_PRODUCER]
    steps = producer["steps"]
    assert producer["outputs"] == {"key": ARTIFACT_KEY}
    identity = _only(steps, lambda step: step.get("id") == "identity")
    assert _runs(steps[identity], "uv run --no-project python scripts/fetch_docling_models.py --identity")
    lookup = _only(steps, lambda step: step.get("id") == "lookup")
    assert identity < lookup
    assert _uses(steps[lookup], "actions/cache/restore")
    assert steps[lookup]["with"] == {"path": WEIGHTS_PATH, "key": ARTIFACT_KEY, "lookup-only": True}
    # A warm run ends at the lookup, which transfers nothing: every later step only runs on a miss.
    assert all(step.get("if") == ON_A_MISS for step in steps[lookup + 1 :])
    download = _only(steps, _downloads_weights)
    check = _only(steps, lambda step: step.get("run") == CHECK_WEIGHTS)
    save = _only(steps, lambda step: _uses(step, "actions/cache/save"))
    assert lookup < download < check < save
    assert steps[save]["with"] == {"path": WEIGHTS_PATH, "key": ARTIFACT_KEY}
    # No job keeps a restore-and-save cache of the weights; only the producer stores them.
    for name, job in jobs.items():
        assert not any(_uses(step, "actions/cache") for step in job["steps"]), name
        if name != WEIGHTS_PRODUCER:
            assert not any(_uses(step, "actions/cache/save") for step in job["steps"]), name
    # Every consumer waits for the producer and restores exactly its artifact, failing instead of fetching on a miss.
    restores: dict[str, int] = {}
    for name in WEIGHTS_CONSUMERS:
        needs = jobs[name].get("needs", [])
        assert WEIGHTS_PRODUCER in ([needs] if isinstance(needs, str) else needs), name
        steps = jobs[name]["steps"]
        restores[name] = _only(steps, lambda step: _uses(step, "actions/cache/restore"))
        assert steps[restores[name]]["with"] == {
            "path": WEIGHTS_PATH,
            "key": PRODUCED_KEY,
            "fail-on-cache-miss": True,
        }, name
    # The test job and the shards check the restored bytes before they parse offline from them.
    for name in ("test", "lifecycle-postgres"):
        steps = jobs[name]["steps"]
        check = _only(steps, lambda step: step.get("run") == CHECK_WEIGHTS)
        offline = _only(steps, lambda step: _runs(step, "DOCLING_ARTIFACTS_PATH="))
        assert restores[name] < check < offline, name
        assert "if" not in steps[check], name
        for line in (
            'echo "DOCLING_ARTIFACTS_PATH=$RUNNER_TEMP/docling-models"',
            'echo "HF_HUB_OFFLINE=1"',
            'echo "TRANSFORMERS_OFFLINE=1"',
        ):
            assert _runs(steps[offline], line), (name, line)
    assert jobs["lifecycle-postgres"]["strategy"]["matrix"]["shard"] == list(range(8))
    # The image build replaces its fetching stage with the restored artifact.
    steps = jobs["image"]["steps"]
    build = _only(steps, lambda step: _runs(step, "docker build"))
    assert restores["image"] < build
    tokens = shlex.split(steps[build]["run"])
    assert "--build-context" in tokens
    assert tokens[tokens.index("--build-context") + 1] == "docling-models=$RUNNER_TEMP/docling-models"


def test_ci_fetches_the_weights_once_and_hands_every_consumer_the_same_artifact() -> None:
    # Given / When / Then
    _assert_weights_wiring(_workflow_jobs())


def _step(jobs: dict[str, Any], job: str, matches: Callable[[dict[str, Any]], bool]) -> dict[str, Any]:
    return next(step for step in jobs[job]["steps"] if matches(step))


def _restore_step(jobs: dict[str, Any], job: str) -> dict[str, Any]:
    return _step(jobs, job, lambda step: _uses(step, "actions/cache/restore"))


def _check_step(jobs: dict[str, Any], job: str) -> dict[str, Any]:
    return _step(jobs, job, lambda step: step.get("run") == CHECK_WEIGHTS)


FETCH_ON_ITS_OWN: Final = 'uv run --no-sync python scripts/fetch_docling_models.py "$RUNNER_TEMP/docling-models"'
WIRING_MUTATIONS: Final[dict[str, Callable[[dict[str, Any]], object]]] = {
    "a shard does not wait": lambda jobs: jobs["lifecycle-postgres"].pop("needs"),
    "the image does not wait": lambda jobs: jobs["image"].pop("needs"),
    "the test job passes a miss": lambda jobs: _restore_step(jobs, "test")["with"].pop("fail-on-cache-miss"),
    "a shard keys its own cache": lambda jobs: _restore_step(jobs, "lifecycle-postgres")["with"].update(
        key="docling-models-${{ hashFiles('engine/uv.lock') }}"
    ),
    "a shard restores and saves": lambda jobs: _restore_step(jobs, "lifecycle-postgres").update(
        uses="actions/cache@55cc8345863c7cc4c66a329aec7e433d2d1c52a9"
    ),
    "the test job downloads too": lambda jobs: jobs["test"]["steps"].append({"run": FETCH_ON_ITS_OWN}),
    "the image fetches in docker build": lambda jobs: _step(
        jobs, "image", lambda step: _runs(step, "docker build")
    ).update(run="docker build --tag maraclaw-engine:ci ."),
    "the test job skips the check": lambda jobs: jobs["test"]["steps"].remove(_check_step(jobs, "test")),
    "a shard checks after parsing starts": lambda jobs: jobs["lifecycle-postgres"]["steps"].append(
        jobs["lifecycle-postgres"]["steps"].pop(
            jobs["lifecycle-postgres"]["steps"].index(_check_step(jobs, "lifecycle-postgres"))
        )
    ),
    "the producer downloads on a warm run": lambda jobs: _step(jobs, WEIGHTS_PRODUCER, _downloads_weights).pop("if"),
    "the producer transfers to look up": lambda jobs: _restore_step(jobs, WEIGHTS_PRODUCER)["with"].pop("lookup-only"),
    "the producer stores unchecked weights": lambda jobs: jobs[WEIGHTS_PRODUCER]["steps"].remove(
        _check_step(jobs, WEIGHTS_PRODUCER)
    ),
    "the producer keys on the whole lock": lambda jobs: jobs[WEIGHTS_PRODUCER]["outputs"].update(
        key="${{ hashFiles('engine/uv.lock') }}"
    ),
    "fewer shards": lambda jobs: jobs["lifecycle-postgres"]["strategy"]["matrix"].update(shard=list(range(7))),
}


@pytest.mark.parametrize("mutate", WIRING_MUTATIONS.values(), ids=WIRING_MUTATIONS.keys())
def test_ci_weights_wiring_rejects_policy_mutations(mutate: Callable[[dict[str, Any]], object]) -> None:
    # Given
    jobs = _workflow_jobs()
    candidate = deepcopy(jobs)
    _ = mutate(candidate)
    assert candidate != jobs
    # When / Then
    with pytest.raises(AssertionError):
        _assert_weights_wiring(candidate)
