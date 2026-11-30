"""Download the docling model weights the document parser runs offline, at pinned Hugging Face commits.

The production image (the `models` stage of the Dockerfile) and CI both run it:

    python scripts/fetch_docling_models.py DESTINATION

DESTINATION is what `DOCLING_ARTIFACTS_PATH` points at. Each model lands in a directory named after its repo id with
"/" as "--", through the downloader `docling-tools models download` uses, so the layout is the one docling reads from an
artifacts path. The network is needed here and nowhere else: `HF_ENDPOINT` selects a mirror. Move a revision only with
the docling version that needs it; CI keys its weights cache on this file.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Final


@dataclass(frozen=True, slots=True)
class PinnedModel:
    repo_id: str
    revision: str

    @property
    def directory(self) -> str:
        return self.repo_id.replace("/", "--")


# The layout model of the standard PDF pipeline, then granite-docling, which the OCR job worker runs.
MODELS: Final = (
    PinnedModel("docling-project/docling-layout-heron", "8f39ad3c0b4c58e9c2d2c84a38465abf757272d8"),
    PinnedModel("ibm-granite/granite-docling-258M", "982fe3b40f2fa73c365bdb1bcacf6c81b7184bfe"),
)


def fetch_models(destination: Path) -> None:
    from docling.models.utils.hf_model_download import download_hf_model

    for model in MODELS:
        _ = download_hf_model(model.repo_id, local_dir=destination / model.directory, revision=model.revision)
        print(f"fetched={model.repo_id}@{model.revision}")


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: python scripts/fetch_docling_models.py DESTINATION", file=sys.stderr)
        return 2
    fetch_models(Path(sys.argv[1]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
