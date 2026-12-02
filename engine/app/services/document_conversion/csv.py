from __future__ import annotations

import codecs
import importlib
import io
from pathlib import Path
from typing import Protocol, cast

from app.services.document_conversion.bounded_input import open_bounded

_SNIFF_HEAD_BYTES = 256 * 1024


class _SheetSpool(Protocol):
    out: str

    def close(self) -> object: ...

    def cleanup(self) -> object: ...


class _Worksheet(Protocol):
    _writer: _SheetSpool | None

    def append(self, values: list[str]) -> object: ...


class _Workbook(Protocol):
    def create_sheet(self) -> _Worksheet: ...

    def save(self, filename: str) -> object: ...


class _OpenpyxlModule(Protocol):
    def Workbook(self, *, write_only: bool = False) -> _Workbook: ...


def _sniff_delimiter(src_file: Path) -> str:
    with open_bounded(src_file) as source:
        head = source.read(_SNIFF_HEAD_BYTES)
    text = codecs.getincrementaldecoder("utf-8-sig")().decode(head)
    lines = [line.strip() for line in text.splitlines() if line.strip()][:10]
    candidates = [",", "\uff0c", ";", "\t", "|"]
    delimiter = ","
    if lines:
        scores = {candidate: sum(line.count(candidate) for line in lines) for candidate in candidates}
        if any(scores.values()):
            delimiter = max(scores, key=lambda candidate: scores[candidate])
    return delimiter


def _discard_spool(worksheet: _Worksheet) -> None:
    """A write-only sheet spools its rows to a temporary file that only `save` removes; a failed conversion must."""
    spool = worksheet._writer
    if spool is not None and Path(spool.out).exists():
        _ = spool.close()
        _ = spool.cleanup()


def _convert_csv_to_xlsx(src_file: Path, tgt_file: Path, target_path: str) -> str:
    import csv

    openpyxl = cast("_OpenpyxlModule", importlib.import_module("openpyxl"))

    delimiter = _sniff_delimiter(src_file)
    workbook = openpyxl.Workbook(write_only=True)
    worksheet = workbook.create_sheet()
    try:
        with io.TextIOWrapper(open_bounded(src_file), encoding="utf-8-sig", newline="") as source:
            for row in csv.reader(source, delimiter=delimiter):
                values = list(row)
                while values and not str(values[-1] or "").strip():
                    _ = values.pop()
                if values:
                    _ = worksheet.append(values)

        tgt_file.parent.mkdir(parents=True, exist_ok=True)
        _ = workbook.save(str(tgt_file))
    except Exception:
        _discard_spool(worksheet)
        raise
    return f"✅ Successfully converted CSV to Excel: {target_path}"
