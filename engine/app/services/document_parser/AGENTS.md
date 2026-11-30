# app/services/document_parser

Inbound document parsing. One local docling integration for every caller. docling runs only in a spawned child, never in the API process. Scanned PDFs are read later by an OCR job (`../../../docs/document-ocr.md`).

## Public API

- `convert_document_isolated` / `convert_document_isolated_async`: spawn, timeout, cleanup, concurrency. The only parse path for requests and tool handlers.
- `ocr_document_isolated_async`: granite-docling OCR of a scanned PDF on its own lane. Only the worker role's `document_ocr` loop calls it.
- `extract_xlsx_sheets_isolated` / `extract_xlsx_sheets_isolated_async`: structured XLSX preview grid through isolated `openpyxl`.
- `convert_document` / `convert_document_path` / `extract_document_text` / `save_extracted_markdown`: in-process. They load docling into the calling process, so only the child workers, tests and `scripts/verify_docling.py` call them.
- `decode_text_bytes` / `is_plain_text_document` / `normalize_markdown` / `format_parse_failure` / `read_bytes_limited`: local text, bounded reads, typed messages.
- `needs_extraction` / `OFFICE_EXTENSIONS` / `document_type` / `preview_kind`: office only (not CSV/HTML/Markdown). `document_type(filename)` is the suffix lookup `OFFICE_EXTENSIONS` is derived from.
- Typed failures (`errors.py`), all subclasses of `DocumentParseError`: `UnsupportedDocumentError`, `ScannedDocumentError`, `EncryptedDocumentError`, `MalformedDocumentError`, `ResourceLimitedDocumentError`, `MissingDocumentPartError`, `DocumentTooLargeError`, `DocumentParseTimeoutError`, `DocumentParseUnavailableError`.

Only `docling_adapter.py` imports docling (and through it torch, transformers and odfdo), always inside functions, so the API process never loads them (`test_api_process_import_does_not_load_docling_or_torch`). Do not import `docling` from routes, tool handlers or the other modules here. Catch the typed subclasses, never a broad `Exception` around them, and `ScannedDocumentError` before `DocumentParseError`.

## Formats

`DocumentType` (`app/core/domain/documents.py`: `pdf docx pptx xlsx odt ods odp epub`) is the one format vocabulary: `sniff_document` returns it, `docling_adapter.py` matches on it, `service.py` maps every suffix to it and `preview_kind` answers with its `pdf docx pptx xlsx` members; `DocumentScope` (`agent` / `enterprise`) is the scope and `DocumentOcrState` the state of an OCR job. That module imports only `enum`, so the API process loads it without docling.

`OFFICE_EXTENSIONS`: OOXML (`.docx .docm .pptx .pptm .ppsx .ppsm .xlsx .xlsm`), `.pdf`, ODF (`.odt .ods .odp`, through odfdo from `docling-slim[format-opendocument]`) and `.epub`. `sniff.py` decides the format from the bytes, never the filename: a mis-named file still parses, an office-suffixed file that is no document is `MalformedDocumentError`, and an encrypted container or an archive bomb is refused before docling reads it.

Legacy binary formats (`.doc .dot .ppt .pot .pps .xls .xlsb .rtf`) are not read: docling has no backend for them and the image has no LibreOffice. They are not in `OFFICE_EXTENSIONS`, so `needs_extraction` is false: chat upload saves the file and says text extraction is not supported for the suffix, `read_document` answers the supported-formats message, and a file upload keeps the original without a sidecar. A legacy file renamed to an office suffix is `UnsupportedDocumentError` from the sniffer (`EncryptedDocumentError` for an encrypted OOXML package); `.xlsb` workbooks are refused the same way.

## Callers

- Chat upload: `app/api/upload.py`. Async callers use `convert_document_isolated_async`; keep synchronous extraction for synchronous callers. Bounded read. Typed extract failures. A scanned PDF queues OCR and the reply is a bracketed pending message with no text; without an agent it is a failure message.
- Agent + enterprise sidecars: `app/api/files.py` `_persist_office_sidecar` (isolated). Names the `.md` from the original filename, not a materialized copy (S3 temp stems). Does not overwrite an existing `{stem}.md`. A scanned PDF raises `ScannedDocumentError` out of it and `_sidecar_or_queue_ocr` queues the job, so the upload response carries `FileUploadResponse.ocr_status = "queued"`.
- Preview: DOCX/PPTX read the companion `.md` first (no parser slot), else live text via isolated convert, capped at `PREVIEW_MAX_CHARS`. XLSX `sheets` via isolated `openpyxl`; `text` comes from the companion, else the sheets, and only when neither exists from one isolated convert. PDF preview stays a download URL.
- `read_document`: storage bytes + isolated convert (`agent_tool_exec/document_reading.py`, `documents.py`). Does **not** go through the 10 MiB temp-workspace materialize. Enterprise `enterprise_info/` uses `enterprise_info_{tenant_id}`. A scanned PDF returns its sidecar text when it exists, else a message for the job's state (in progress, failed, superseded, no text recognized), and queues a job when there is none.

Outbound CSV/HTML/Markdown generation stays in `document_conversion/`. Do not route CSV/HTML/Markdown through the parser.

## Bounds

50 MiB input (uploads and `read_document`), 2M-char parser output (callers may request less; `read_document` caps at 20_000; preview caps at 8_000), 5 s slot wait + 45 s kill budget (`TIMEOUT_SECONDS`; the sum stays under the 60 s ALB idle timeout), 2 concurrent parse workers shared by synchronous and asynchronous callers. Docling stops reading a PDF 15 s before the kill (`document_timeout` 30 s) and returns the pages it finished with a truncation note; if it finished none, `DocumentParseTimeoutError`. A PDF is cut at 200 pages (`PDF_MAX_PAGES`, noted in the text). Zip containers (OOXML, ODF, EPUB) are checked in `sniff.py` from the central directory: 5000 members, 64 MiB per member, 256 MiB expanded (docling gets the same numbers). An ODS that repeats more than 100_000 cells is `ResourceLimitedDocumentError`.

Each child runs in its own session with `RLIMIT_AS` 8 GiB (the OCR child 12 GiB; macOS refuses it and the other limits still apply), `RLIMIT_FSIZE` 64 MiB, no core dump, and `HF_HUB_OFFLINE` / `TRANSFORMERS_OFFLINE` set. `DOCUMENT_PARSER_CPUS` (default 4, 1..32) is the one CPU knob for every docling child, parse and OCR alike: the accelerator `num_threads`, `OMP_NUM_THREADS` / `MKL_NUM_THREADS` / `OPENBLAS_NUM_THREADS` / `DOCLING_NUM_THREADS`, `sched_setaffinity` on Linux, and `RLIMIT_CPU` = cpus x kill budget + 5 s. Set the container CPU quota and this value together.

Slots are `app.core.thread_slots.ThreadSlots`: async callers park on a future (no waiter thread, no polling) and run the job on the parser's own two-thread pool, never the default executor. Cancellation while waiting never starts a late worker. Cancellation or timeout terminates and reaps the whole process group off the event loop; repeated cancellation waits for the same cleanup. Capacity and temporary files are released only after confirmed reap. Unconfirmed cleanup quarantines both until process shutdown. Isolation is crash/timeout containment, not a jail.

## Scanned PDFs and OCR

The sync parse raises `ScannedDocumentError` for a PDF with no text layer. Only a fully image-only PDF qualifies: a PDF with text on some pages and scans on others returns the text-layer result alone, and its scanned pages are silently missing (known limitation, no OCR is queued for it).

OCR is asynchronous and never runs in a request. The caller queues a `document_ocr_jobs` row (`app/services/document_sidecar.py` `queue_ocr_for_scanned`, over `document_ocr_jobs.enqueue_document_ocr`; the same module names the sidecars). The worker role's `document_ocr` loop (`app/services/document_ocr_worker.py`) leases the job, runs `ocr_document_isolated_async` and writes the `{stem}.md` sidecar with `create_bytes_if_absent`, so an existing file is never replaced. Job table, states, retries and settings: `../../../docs/document-ocr.md`, not repeated here. Uploads never wait for it.

The OCR child runs granite-docling on CPU, on its own single-slot `document-ocr` lane (`ThreadSlots`), so a run never starves the 5 s slot wait of a parse. It is killed at `DOCUMENT_OCR_TIMEOUT_SECONDS` (default 3600, at most 7200) and reads at most `DOCUMENT_OCR_MAX_PAGES` pages (default 3, 1..100) counted from page 1; later pages are not read and the text says so. The cap and the budget exist because OCR takes about 15 minutes a page on 4 Linux CPUs. Blank pages inside the cap are dropped before the model loads (`blank_pages.py`, `BLANK_PAGE_STDDEV`), so an all-blank document raises `UnsupportedDocumentError` without touching the weights and the worker settles it as `empty`.

## Weights and tests

The layout model (`docling-layout-heron`) and granite-docling are fetched at pinned revisions by `scripts/fetch_docling_models.py`, baked into the image and read from `DOCLING_ARTIFACTS_PATH` with `HF_HUB_OFFLINE=1` and `TRANSFORMERS_OFFLINE=1`. A PDF parse or an OCR run without them raises `DocumentParseUnavailableError`: it fails closed and never downloads at runtime. Other formats need no weights. Tests that parse PDFs or run OCR need `DOCLING_ARTIFACTS_PATH` pointing at the same weights (the `docling_weights` fixture fails without it, never skips); `engine-ci.yml` restores them from a cache. Prove an image or host converts offline with `scripts/verify_docling.py` (also run during the production image build).
