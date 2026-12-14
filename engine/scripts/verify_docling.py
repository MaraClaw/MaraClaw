"""Prove docling converts documents offline in the production image.

Runs at image build time, after the application and the baked weights are in place:

    python /app/scripts/verify_docling.py

It reads `DOCLING_ARTIFACTS_PATH` like the engine does, requires the offline switches the image sets, refuses weights that
are not the artifact `scripts/fetch_docling_models.py` seals for this image's lock and pins (every file is hashed again
against the seal; a partial, damaged or stale artifact stops here), and converts the supported.docx, supported.pdf and
table_image.pdf fixtures through `convert_document`. The PDFs take the standard pipeline
from the baked layout, TableFormer and RapidOCR weights: table_image.pdf must come back with its table rows and the text of
its picture. The granite-docling weights only have to be there: a CPU run of them takes minutes per page.
"""

from __future__ import annotations

import importlib.metadata
import os
import sys
from pathlib import Path

ENGINE = Path(__file__).resolve().parents[1]
FIXTURES = ENGINE / "tests" / "fixtures" / "documents"
CONVERSIONS = (
    ("supported.docx", ("Quarterly Report",)),
    ("supported.pdf", ("Hello from PDF",)),
    ("table_image.pdf", ("| Item | Qty | Price |", "| Widget | 4 | 12.50 |", "| Gizmo | 1 | 99.00 |", "RECEIPT 7305")),
)
OFFLINE_SWITCHES = ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE")


def main() -> int:
    # The script directory, not the application root, leads sys.path when this file is run by path.
    sys.path.insert(0, str(ENGINE))
    from app.config import get_settings
    from app.services.document_parser import DocumentParseError, convert_document
    from scripts.fetch_docling_models import ArtifactError, check_artifact

    print(f"python={sys.version.split()[0]}")
    print(f"docling={importlib.metadata.version('docling')}")
    for switch in OFFLINE_SWITCHES:
        if os.environ.get(switch) != "1":
            print(f"{switch} must be 1: the image has to parse without a network", file=sys.stderr)
            return 1
    artifacts = Path(get_settings().DOCLING_ARTIFACTS_PATH)
    try:
        check_artifact(artifacts)
    except ArtifactError as exc:
        print(f"{artifacts} is not the pinned docling weights artifact: {exc}", file=sys.stderr)
        return 1
    print(f"weights_ok={artifacts}")
    for name, needles in CONVERSIONS:
        try:
            markdown = convert_document((FIXTURES / name).read_bytes(), name)
        except DocumentParseError as exc:
            print(f"{name} did not convert: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 1
        # Table cells are padded to a column width, so compare with runs of whitespace collapsed.
        squashed = " ".join(markdown.split())
        if lost := next((needle for needle in needles if needle not in squashed), None):
            print(f"{name} lost {lost!r}; got:\n{markdown[:400]}", file=sys.stderr)
            return 1
        print(f"convert_ok={name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
