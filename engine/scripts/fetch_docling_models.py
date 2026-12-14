"""Download the docling model weights the document parser runs offline, at pinned revisions and checksums, and seal them.

The production image (the `docling-fetch` stage of the Dockerfile) and CI's `docling-weights` job run it:

    python scripts/fetch_docling_models.py DESTINATION
    python scripts/fetch_docling_models.py --check DESTINATION
    python scripts/fetch_docling_models.py --identity

DESTINATION is what `DOCLING_ARTIFACTS_PATH` points at. Two kinds of weights land there, in the layout docling reads from
an artifacts path:

- Hugging Face repositories at pinned commit SHAs, each in a directory named after its repo id with "/" as "--": the
  layout model and granite-docling whole, through the downloader `docling-tools models download` uses, and the accurate
  TableFormer weights alone (two files of `docling-project/docling-models`, each checked against its sha256).
  `HF_ENDPOINT` selects a mirror.
- The RapidOCR torch weights for the language the adapter pins (`en`; docling resolves `ch` to the same files), in
  `RapidOcr/`, from the ModelScope host RapidOCR publishes them on, each file checked against its sha256. `HF_ENDPOINT`
  does not reach that host: a build without access to it needs its own copy of these four files.

A checksum mismatch fails the run and leaves no file behind. The network is needed here and nowhere else. Move a revision
or a URL only with the docling version that needs it.

The fetch ends by sealing DESTINATION with `docling-weights.json`: the artifact's identity (the docling version of the
`uv.lock` beside `scripts/`, and every revision, checksum and URL pinned below) and the size and sha256 of every file it
holds. huggingface_hub's `.cache` bookkeeping goes first, so the same pins always seal the same bytes. `--check` hashes
every file again and refuses DESTINATION unless every weight directory holds files, every pinned file has its pinned
sha256 and the seal is exactly what the fetch would write for those files under the current lock and pins: a partial,
damaged or stale artifact never passes, however it was stored or transferred. `--identity` prints the name CI stores the
artifact under; it needs nothing but the standard library, so it runs before any dependency is installed.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Final

_CHUNK_BYTES: Final = 1024 * 1024
_TIMEOUT_SECONDS: Final = 30.0
_HF_ENDPOINT: Final = "https://huggingface.co"
# The seal at the root of DESTINATION, and the version of its layout. CI names the stored artifact by the identity, not by
# this script's hash: bump _MANIFEST_FORMAT with any change to what a fetch leaves or seals, or every --check refuses the
# artifact CI already stored under the unchanged name.
MANIFEST: Final = "docling-weights.json"
_MANIFEST_FORMAT: Final = 1
# The lock of this checkout (the image keeps it at /app, beside /app/scripts); its docling entry names the parser.
LOCK_FILE: Final = Path(__file__).resolve().parents[1] / "uv.lock"
_LOCKED_DOCLING: Final = 'name = "docling"\nversion = "'
# What huggingface_hub keeps in a local_dir besides the repository's files: locks and per-download metadata.
_HF_BOOKKEEPING: Final = ".cache"


@dataclass(frozen=True, slots=True)
class PinnedFile:
    path: str
    sha256: str
    # Where a file that does not come from Hugging Face is downloaded from.
    url: str = ""


@dataclass(frozen=True, slots=True)
class PinnedModel:
    repo_id: str
    revision: str
    # The only files of the repository that are downloaded, each checked; the whole repository when empty.
    files: tuple[PinnedFile, ...] = ()

    @property
    def directory(self) -> str:
        return self.repo_id.replace("/", "--")


_TABLEFORMER_ACCURATE: Final = "model_artifacts/tableformer/accurate"

# The layout model of the standard PDF pipeline, the accurate TableFormer weights it rebuilds tables with (tag v2.3.0, the
# revision docling downloads), then granite-docling v2 (500M), which the OCR job worker runs.
MODELS: Final = (
    PinnedModel("docling-project/docling-layout-heron", "8f39ad3c0b4c58e9c2d2c84a38465abf757272d8"),
    PinnedModel(
        "docling-project/docling-models",
        "fc0f2d45e2218ea24bce5045f58a389aed16dc23",
        files=(
            PinnedFile(
                f"{_TABLEFORMER_ACCURATE}/tableformer_accurate.safetensors",
                "2a7d6c924b3cd12fb99a09280ca9c33a89c5d60b93253617d2e088c1a40374d9",
            ),
            PinnedFile(
                f"{_TABLEFORMER_ACCURATE}/tm_config.json",
                "984e122ceb8ccf84d84c9d2882f6f2302a44b4f1e577babd6289892c36f3cffd",
            ),
        ),
    ),
    PinnedModel("ibm-granite/granite-docling-v2-500m", "54ee27705cf09546fe711a6641a30fc65db52bf9"),
)

# The checkpoints `RapidOcrModel` resolves for the torch backend and the `en` language (`ch` resolves to the same four) at
# the small model size: detection, angle classification and recognition, plus the recognizer's character list. Each
# lands directly in `RapidOcr/`.
RAPIDOCR_DIRECTORY: Final = "RapidOcr"
_RAPIDOCR_RELEASE: Final = "https://www.modelscope.cn/models/RapidAI/RapidOCR/resolve/v3.10.0"
RAPIDOCR_FILES: Final = (
    PinnedFile(
        "PP-OCRv6_det_small.pth",
        "fbdc74c97ea7b770ab22cbdc1bba01a52bdf1975efcf3442057356d622b05d54",
        f"{_RAPIDOCR_RELEASE}/torch/PP-OCRv6/det/PP-OCRv6_det_small.pth",
    ),
    PinnedFile(
        "ch_ppocr_mobile_v2.0_cls_mobile.pth",
        "bfe13860824b3365c0c7f7ccfcddc8ff11645c60051739ff18bc9913f60c98e1",
        f"{_RAPIDOCR_RELEASE}/torch/PP-OCRv4/cls/ch_ppocr_mobile_v2.0_cls_mobile.pth",
    ),
    PinnedFile(
        "PP-OCRv6_rec_small.pth",
        "0107b2ad694ccc9b1db7cf9ed3ffbc93d1795d9e08d9cf823127243a87bce516",
        f"{_RAPIDOCR_RELEASE}/torch/PP-OCRv6/rec/PP-OCRv6_rec_small.pth",
    ),
    PinnedFile(
        "ppocrv6_dict.txt",
        "b5f2bfe2bdd9448429e3e82b51c789775d9b42f2403d082b00662eb77e401c5d",
        f"{_RAPIDOCR_RELEASE}/paddle/PP-OCRv6/rec/PP-OCRv6_rec_small/ppocrv6_dict.txt",
    ),
)

# Every directory of DESTINATION a PDF parse reads weights from.
WEIGHT_DIRECTORIES: Final = (*(model.directory for model in MODELS), RAPIDOCR_DIRECTORY)


class ArtifactError(Exception):
    """DESTINATION is not the complete artifact this script seals for the current lock and pins."""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(_CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()


def _download(url: str, sha256: str, target: Path) -> None:
    import httpx

    if target.is_file() and _sha256(target) == sha256:
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(f"{target.name}.part")
    digest = hashlib.sha256()
    with (
        httpx.stream("GET", url, follow_redirects=True, timeout=_TIMEOUT_SECONDS) as response,
        partial.open("wb") as stream,
    ):
        _ = response.raise_for_status()
        for chunk in response.iter_bytes(_CHUNK_BYTES):
            digest.update(chunk)
            _ = stream.write(chunk)
    if digest.hexdigest() != sha256:
        partial.unlink()
        raise ValueError(f"{url} is {digest.hexdigest()}, not the pinned sha256 {sha256}")
    _ = partial.replace(target)


def locked_docling_version() -> str:
    """The docling version `uv.lock` pins: the parser these weights are fetched for."""
    packages = LOCK_FILE.read_text(encoding="utf-8").split("[[package]]\n")
    entries = [package.removeprefix(_LOCKED_DOCLING) for package in packages if package.startswith(_LOCKED_DOCLING)]
    if len(entries) != 1:
        raise ArtifactError(f"{LOCK_FILE} pins {len(entries)} docling versions, not one")
    return entries[0].partition('"')[0]


def _identity(docling: str) -> dict[str, object]:
    return {
        "format": _MANIFEST_FORMAT,
        "docling": docling,
        "models": [
            {
                "repo_id": model.repo_id,
                "revision": model.revision,
                "files": {file.path: file.sha256 for file in model.files},
            }
            for model in MODELS
        ],
        "rapidocr": {file.path: {"url": file.url, "sha256": file.sha256} for file in RAPIDOCR_FILES},
    }


def _dumps(value: object) -> str:
    return json.dumps(value, indent=2, sort_keys=True) + "\n"


def artifact_key() -> str:
    """The name of the artifact the current lock and pins describe: CI stores and restores the weights under it."""
    docling = locked_docling_version()
    return f"docling-models-{docling}-{hashlib.sha256(_dumps(_identity(docling)).encode()).hexdigest()}"


def _files(destination: Path) -> dict[str, tuple[int, str]]:
    """The size and sha256 of every file under DESTINATION but the seal, by its path relative to DESTINATION."""
    return {
        path.relative_to(destination).as_posix(): (path.stat().st_size, _sha256(path))
        for path in sorted(destination.rglob("*"))
        if path.is_file() and path != destination / MANIFEST
    }


def _manifest(files: dict[str, tuple[int, str]]) -> str:
    return _dumps(
        {
            "identity": _identity(locked_docling_version()),
            "files": {path: {"size": size, "sha256": sha256} for path, (size, sha256) in files.items()},
        }
    )


def seal_artifact(destination: Path) -> None:
    """Record the identity of the current lock and pins and every file DESTINATION holds now."""
    _ = (destination / MANIFEST).write_text(_manifest(_files(destination)), encoding="utf-8")


def _pinned_files() -> tuple[tuple[str, str], ...]:
    return (
        *((f"{model.directory}/{file.path}", file.sha256) for model in MODELS for file in model.files),
        *((f"{RAPIDOCR_DIRECTORY}/{file.path}", file.sha256) for file in RAPIDOCR_FILES),
    )


def check_artifact(destination: Path) -> None:
    """Refuse DESTINATION unless it is, byte for byte, the artifact the fetch seals for the current lock and pins."""
    seal = destination / MANIFEST
    if not seal.is_file():
        raise ArtifactError(f"{seal} is missing: the weights were not sealed by scripts/fetch_docling_models.py")
    files = _files(destination)
    if empty := [name for name in WEIGHT_DIRECTORIES if not any(path.startswith(f"{name}/") for path in files)]:
        raise ArtifactError(f"no weights in {', '.join(empty)}")
    for path, sha256 in _pinned_files():
        if (found := files.get(path)) is None or found[1] != sha256:
            raise ArtifactError(f"{path} is missing or not the pinned sha256 {sha256}")
    sealed = seal.read_bytes().decode("utf-8", errors="replace")
    expected = _manifest(files)
    if sealed != expected:
        diff = difflib.unified_diff(
            sealed.splitlines(keepends=True), expected.splitlines(keepends=True), "sealed", "present", n=0
        )
        raise ArtifactError(f"{seal} does not describe these files under this lock and these pins:\n{''.join(diff)}")


def fetch_models(destination: Path) -> None:
    from docling.models.utils.hf_model_download import download_hf_model

    # An earlier seal does not describe what this run leaves: the seal is written again once every file is in place.
    (destination / MANIFEST).unlink(missing_ok=True)
    endpoint = (os.environ.get("HF_ENDPOINT") or _HF_ENDPOINT).rstrip("/")
    for model in MODELS:
        directory = destination / model.directory
        if model.files:
            for file in model.files:
                url = f"{endpoint}/{model.repo_id}/resolve/{model.revision}/{file.path}"
                _download(url, file.sha256, directory / file.path)
        else:
            _ = download_hf_model(model.repo_id, local_dir=directory, revision=model.revision)
            if (bookkeeping := directory / _HF_BOOKKEEPING).exists():
                shutil.rmtree(bookkeeping)
        print(f"fetched={model.repo_id}@{model.revision}")
    for file in RAPIDOCR_FILES:
        _download(file.url, file.sha256, destination / RAPIDOCR_DIRECTORY / file.path)
        print(f"fetched={file.url} sha256={file.sha256}")
    seal_artifact(destination)
    print(f"sealed={destination / MANIFEST}")


def main() -> int:
    match sys.argv[1:]:
        case ["--identity"]:
            print(artifact_key())
        case ["--check", destination]:
            try:
                check_artifact(Path(destination))
            except ArtifactError as exc:
                print(f"{destination} is not the pinned docling weights artifact: {exc}", file=sys.stderr)
                return 1
            print(f"checked={destination}")
        case [destination] if not destination.startswith("-"):
            fetch_models(Path(destination))
        case _:
            print(
                "usage: python scripts/fetch_docling_models.py DESTINATION | --check DESTINATION | --identity",
                file=sys.stderr,
            )
            return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
