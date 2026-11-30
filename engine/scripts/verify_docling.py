"""Prove docling converts documents offline in the production image.

Runs at image build time, after the application and the baked weights are in place:

    python /app/scripts/verify_docling.py

It reads `DOCLING_ARTIFACTS_PATH` like the engine does, requires the offline switches the image sets, and converts the
supported.docx and supported.pdf fixtures through `convert_document`. The PDF takes the standard pipeline from the
baked layout weights. The granite-docling weights only have to be there: a CPU run of them takes minutes per page.
"""

from __future__ import annotations

import importlib.metadata
import os
import sys
from pathlib import Path

ENGINE = Path(__file__).resolve().parents[1]
FIXTURES = ENGINE / "tests" / "fixtures" / "documents"
CONVERSIONS = (("supported.docx", "Quarterly Report"), ("supported.pdf", "Hello from PDF"))
OFFLINE_SWITCHES = ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE")


def main() -> int:
    # The script directory, not the application root, leads sys.path when this file is run by path.
    sys.path.insert(0, str(ENGINE))
    from app.config import get_settings
    from app.services.document_parser import DocumentParseError, convert_document
    from scripts.fetch_docling_models import MODELS

    print(f"python={sys.version.split()[0]}")
    print(f"docling={importlib.metadata.version('docling')}")
    for switch in OFFLINE_SWITCHES:
        if os.environ.get(switch) != "1":
            print(f"{switch} must be 1: the image has to parse without a network", file=sys.stderr)
            return 1
    artifacts = Path(get_settings().DOCLING_ARTIFACTS_PATH)
    for model in MODELS:
        directory = artifacts / model.directory
        if not directory.is_dir() or not any(not entry.name.startswith(".") for entry in directory.iterdir()):
            print(f"missing or empty model weights: {directory}", file=sys.stderr)
            return 1
        print(f"weights_ok={model.directory}")
    for name, needle in CONVERSIONS:
        try:
            markdown = convert_document((FIXTURES / name).read_bytes(), name)
        except DocumentParseError as exc:
            print(f"{name} did not convert: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 1
        if needle not in markdown:
            print(f"{name} lost {needle!r}; got:\n{markdown[:400]}", file=sys.stderr)
            return 1
        print(f"convert_ok={name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
