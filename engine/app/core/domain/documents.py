"""Document scopes, file types and OCR job states the parser, the preview APIs and the OCR job queue share."""

from enum import StrEnum


class DocumentScope(StrEnum):
    AGENT = "agent"
    ENTERPRISE = "enterprise"


class DocumentType(StrEnum):
    PDF = "pdf"
    DOCX = "docx"
    PPTX = "pptx"
    XLSX = "xlsx"
    ODT = "odt"
    ODS = "ods"
    ODP = "odp"
    EPUB = "epub"


class DocumentOcrState(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    DONE = "done"
    EMPTY = "empty"
    SUPERSEDED = "superseded"
    FAILED = "failed"
