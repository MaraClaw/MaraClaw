# Document OCR sidecars

The inbound parse reads a PDF with RapidOCR, so an image-only PDF with legible print is parsed in the request. When the parse still finds no text (a blank page, or a scan RapidOCR cannot read) it raises `ScannedDocumentError`, and the granite-docling OCR runs as a job. Instead of making the upload wait for it
(minutes per document on CPU), the request stores the original, queues one job, and the `worker` role writes the markdown
`{stem}.md` sidecar later, next to the original (`{filename}.md` when that name is taken), and records on the job which
file it published and the identity of its bytes. `read_document` answers from that record, never from a name: a
`{stem}.md` somebody else wrote is not the OCR text. Until the job settles, `read_document` reports its state.

## Who enqueues

The upload and file-write callers (`app/api/upload.py`, `app/api/files.py`, the `read_document` tool path) call, after the
sync parse raised `ScannedDocumentError` and **inside their request transaction**:

```python
await enqueue_document_ocr(  # app/services/document_ocr_jobs.py, keyword-only; True when it queued a job
    scope=DocumentScope,  # AGENT or ENTERPRISE (app/core/domain/documents.py), stored as the text "agent" / "enterprise"
    agent_id=UUID | None,  # required for AGENT; the agent's files live under "{agent_id}/..."
    tenant_id=UUID | None,  # required for ENTERPRISE (knowledge base "enterprise_info_{tenant_id}/...")
    storage_key=str,  # the stored original
    sidecar_keys=[str, ...],  # candidate sidecar keys, in the order to try; the caller computes them
    filename=str,  # original name, passed to the OCR
    content_sha256=str,  # lowercase hex SHA-256 of the stored original
    size_bytes=int,
)
await document_ocr_result(  # what the newest job for exactly these bytes in this scope settled on, or None
    scope=DocumentScope,
    agent_id=UUID | None,
    tenant_id=UUID | None,
    storage_key=str,
    content_sha256=str,  # lowercase hex SHA-256 of the bytes the caller holds now
)  # DocumentOcrResult(state, publication, sidecar_keys), app/records/document_ocr_job.py
```

A handler only inserts a row. It never starts OCR, a loop or a background task, and a rolled-back request leaves no job.
The callers own the sidecar naming rules (`{stem}.md`, then `{filename}.md`); this module never imports them.
Only the id the scope uses is stored: an agent job belongs to its agent (an agent may belong to no organization, and may change company), an enterprise job to its tenant.

Enqueue is idempotent: one `pending` or `running` job exists per (`storage_key`, `content_sha256`) (a partial unique
index), so a second enqueue of the same bytes returns `False` and queues nothing. Other bytes under the same key, or the
same bytes once the first job settled, queue a new job. A settled job disappears after `DOCUMENT_OCR_RETENTION_DAYS` (or
with its agent or tenant), and the lookup then reports `None` again: the original is parsed and queued again by the next
read, and a file the old job left behind answers nothing until a new job records it.

`document_ocr_result` is the one lookup, and it proves content: the newest job, in any state, with the same
`storage_key`, scope, owner id and `content_sha256` (`ix_document_ocr_jobs_input`; the unique index above covers active jobs
only), as a `DocumentOcrResult`. Other bytes under the key, another agent, the other scope and a purged job have no result,
and nothing answers for a key alone. `read_document` (`ScannedPdf` in `app/services/agent_tool_exec/scanned_documents.py`)
asks for every PDF before the parser, with the digest of the bytes it has just read from storage, and answers a result
without taking a parse slot. The digest is of bytes from independent ranged reads, so a result answers only after one
bounded version lookup confirms the stored object still has the spool's size and content hash (the SHA-256 on local
storage, the single-part ETag on S3). No result, a mismatch, or a lookup that fails, parses the file as before; a scan the
parse finds asks again (the first answer is kept for the read), and a lookup that still fails is reported, never guessed.
The reply by result:

| Result | Reply |
|---|---|
| `pending`, `running` | In progress; names the file the text will be saved as. Nothing is queued. |
| `failed`, `superseded`, `empty` | The state's message, with no promise of a file. Nothing is queued. |
| `done`, published | The text of the recorded `output_key`, read with a bound of the recorded size and returned only when its size and SHA-256 are the recorded ones, checked before it is decoded or truncated. |
| `done`, published, file changed | A message naming the file as changed since the OCR wrote it; its text is not returned and nothing is queued. The file stays readable as the text file it is. |
| `done`, published, file gone | The job is queued again. No other name is read in its place. |
| `done`, occupied | A message that every file name the OCR may use is taken by another file, naming them; nothing is queued while they all exist, so reading again repeats the message and starts no inference. The job is queued again once one of them is free. |
| `done`, no publication | The job predates the record: it proves nothing, so the job is queued again. |
| none | The file is parsed and its job queued. |

## States

The states are the `DocumentOcrState` StrEnum in `app/core/domain/documents.py`; the `document_ocr_jobs.state` CHECK keeps the same six values as text.

| State | Meaning |
|---|---|
| `pending` | Queued, or waiting for `available_at` after a retryable failure. |
| `running` | Claimed under a lease (`claim_token`, `lease_expires_at`). |
| `done` | The sidecar was written or found holding exactly this text (`publication = 'published'`: the `output_key` among the candidates and the SHA-256 and size of its bytes), or every candidate name was already taken by another file (`publication = 'occupied'`, no output; nothing is overwritten). A job done before the record has no publication. |
| `empty` | The OCR found no text. No sidecar. |
| `superseded` | The original was replaced or deleted before the sidecar could be written. No sidecar. |
| `failed` | A permanent error or the attempts ran out; `last_error` holds a short code, never a message. |

Only `pending` and `running` rows have no `settled_at`. A running row holds a claim token and a lease, and nothing else does.
Only a `done` row has a publication, and the columns stay consistent by a CHECK (`ck_document_ocr_jobs_publication`): a published
output carries its key, digest and size together, and its key is one of the job's `sidecar_keys`. The text is never kept
there: the checkpoint is deleted by the settlement that records the publication.

## Worker

`app/services/document_ocr_worker.py` runs as the required, supervised `document_ocr` loop of the `worker` role. All of its
state is in the row, so a restart or a crash loses nothing. One pass claims one job (`FOR UPDATE SKIP LOCKED`) and runs it;
a pass that claimed nothing sleeps `DOCUMENT_OCR_POLL_SECONDS`. A job takes minutes on CPU (bounded by the
parser's `DOCUMENT_OCR_TIMEOUT_SECONDS`) and a worker process runs one job at a time, so the queue drains serially per
process. A pass beats after it finishes, an idle one included; a job runs inside
`loop_progress().exempt(restart_on_error=False)`, because the OCR outlives the progress budget. Database errors from the claim and the purge are retried in place with capped backoff
(1 to 30 seconds) and never beat. A cancellation is never swallowed and settles nothing.

1. **Claim.** Taking a job counts an attempt and leases it for `DOCUMENT_OCR_LEASE_SECONDS`. A `running` job whose lease
   lapsed is claimable again under a new token, so a job recovered after a crash is simply run again, from its checkpoint
   when it has one; the sidecar write is idempotent. A job with `DOCUMENT_OCR_MAX_ATTEMPTS` claims already used is failed
   as `attempt_limit` instead of run, so a document that kills the worker cannot loop forever.
2. **Renew.** While the OCR runs, the lease is renewed every 30 seconds. A renewal that raises a database error is retried
   at the next interval; one that finds the job reclaimed (or its row gone) cancels the OCR and drops the job to its new
   owner. Settlement and renewal are fenced by the claim token alone, so a holder whose lease lapsed with nobody
   reclaiming it still finishes its whole OCR run.
3. **Read.** The original is read with the bounded storage read (`MAX_INPUT_BYTES`) and its SHA-256 compared with the job's.
   A missing original or a different digest settles `superseded` before any OCR. Every claim does this, a resumed one
   included.
4. **Resume or OCR.** The job's checkpoint is read first (`load_checkpoint`, fenced on the claim token, so a stale claim
   reads nothing). One whose identity equals the job's current one is published as it is and the model does not run again:
   the identity is the original's digest, the scope and owner, the page cap below and `OCR_MODEL_OPTIONS` (the OCR
   preset, dtype, token cap and picture-class export). Any other checkpoint is ignored, and the OCR below replaces it.
   Without a matching checkpoint, `ocr_document_isolated_async(data, filename, max_pages=...)` runs in the parser's
   killable child and reads at most the page cap of the job's organization tier (`OrganizationOcrPageLimit`: Pro 2, Max 3,
   Ultra 5), counted from page 1.
   An enterprise job takes its own organization's tier, an agent job its agent's, a system agent's included (a system
   organization has a tier too). A job with no organization to read a tier from, an agent whose row is gone or an agent
   with none, reads the Pro cap.
   `UnsupportedDocumentError` or blank text settles `empty`; so does a page of shapes and no words: granite labels each
   shape a picture of class `other`, and the Markdown export leaves a picture's class out because it is the model's guess,
   not text read from the page.
   A page that reaches the model's token cap (2048) has no closing tag, so docling reads it as nothing. When no page was
   read, the parse raises `ResourceLimitedDocumentError` (`limit="ocr_page_tokens"`), which settles `failed` as
   `resource_limited` on the first attempt, because a retry reads the same page the same way. When other pages were read, their
   text is written with a final note that says how many pages the OCR could not read.
5. **Checkpoint.** The text is stored as the job's checkpoint before anything is published, so a later claim publishes
   exactly these bytes. The write is fenced on the claim token: a refusal means the job was reclaimed (or its row is gone)
   and the run is dropped like a failed renewal; a database error is logged and the publish goes on without a checkpoint.
   Text over 1 MiB of UTF-8 (`OCR_CHECKPOINT_MAX_BYTES`, also a CHECK on the column) is published without one, and a scan
   with no text is never checkpointed.
6. **Re-check.** The original is read and hashed again before the write: minutes to an hour may have passed, and a sidecar of replaced
   bytes would occupy the name the new original's job needs. A change settles `superseded`. A claim that resumed from a
   checkpoint skips this second read, because the first one just ran.
7. **Write.** The markdown is written as UTF-8 `text/plain; charset=utf-8` with `create_bytes_if_absent`, trying each
   `sidecar_keys` candidate in order: the first free name wins and a taken name is skipped. An existing file is never
   overwritten. A taken name that holds exactly this text is the job's own earlier write, whose settlement was lost (a
   crash, or settlement errors past their retries): it counts as written, so the next name does not get a second copy.
   Any other content is somebody's file and is skipped, and a user's edit of the job's earlier write is such a file. The
   candidate that holds the text is the job's output; it settles `done` with that key and the digest and size of the
   UTF-8 bytes, in the same fenced statement that deletes the checkpoint, so a worker whose claim was taken over cannot
   replace what the new holder recorded. When every name is taken the job settles `done` as `occupied`, with a log line and
   no output. A text past the checkpoint bound has no checkpoint to publish from, so a claim after a lost settlement reads the
   pages again and recognizes its earlier file only if the new reading is byte for byte the same. For an agent job the write runs inside
   `guest_write_section(agent_id)` (the shared fence against OpenClaw cutovers and transfer cleanup), held only for the
   write, never across the OCR; the lease is renewed under it, which proves the job (and so the agent) still exists. An
   enterprise job needs no guest fence. Writes go through `get_storage_backend()`, never the guest disk.

## Failures and retry

| Failure | Result | `last_error` |
|---|---|---|
| `MalformedDocumentError`, `MissingDocumentPartError` | `failed` | `malformed` |
| `EncryptedDocumentError` | `failed` | `encrypted` |
| `ResourceLimitedDocumentError` (a page over the OCR's token cap included) | `failed` | `resource_limited` |
| `DocumentTooLargeError`, an original past `MAX_INPUT_BYTES` | `failed` | `too_large` |
| other `DocumentParseError` | `failed` | `parse_failed` |
| `DocumentParseTimeoutError`, any `TimeoutError` (the guest lock wait included) | retry | `timeout` |
| `DocumentParseUnavailableError` | retry | `unavailable` |
| OpenClaw gate errors | retry | the gate code (`openclaw_update_in_progress`) |
| storage quota or accounting errors of status 503 or 507 | retry | the quota code |
| HTTP 409, 423, 503 or 507 | retry | `http_<status>` |
| database, OS and S3 transport errors | retry | the exception class name |
| other quota refusals (413, 400) and anything unclassified | `failed` | the quota code, or `unexpected` (logged with its traceback) |

A retry returns the job to `pending` after 60, 240, 960, then 3600 seconds (by the attempt just used), or fails
it when its attempts are spent. An OCR timeout (`DocumentParseTimeoutError`) spent a whole run and its cause (a loaded
host, a heavy document) is still there a minute later, so its retry waits at least 900 seconds; the guest lock wait fails
in a second and keeps the short table. A timeout counts as an attempt like any other claim. A retry keeps the job's
checkpoint, so a failure after the OCR (a closed gate, a storage error) repeats only the publish on the next claim, while
a failure inside the OCR leaves none and the next claim runs it from the start. Settlement is one committed transaction
fenced by the claim token; a database error while settling is retried three times, then left to the lease, which claims
the job again, from its checkpoint when it has one.

## Settings

| Setting | Default | Range | Meaning |
|---|---|---|---|
| `DOCUMENT_OCR_POLL_SECONDS` | 5 | 1 to 60 | Sleep between polls of an empty queue; the progress budget (300 s) covers the top of the range. |
| `DOCUMENT_OCR_LEASE_SECONDS` | 180 | 90 to 3600 | Lease on a claimed job; at least three renewal intervals. |
| `DOCUMENT_OCR_MAX_ATTEMPTS` | 2 | 1 to 20 | Claims one job gets, lapsed leases and OCR timeouts included; a run can take an hour, so 2 is one retry. |
| `DOCUMENT_OCR_RETENTION_DAYS` | 30 | 1 to 365 | Days a settled job stays before it is purged (batches of 500, once a minute per worker). |

## Cleanup

`agent_id` and `tenant_id` reference `agents` and `tenants` with `ON DELETE CASCADE`, so deleting an agent removes its jobs
and deleting a tenant removes its enterprise jobs (and its agents' jobs); `tenant_dao.delete_cascade` needs no entry in
`TENANT_DELETE_CLEANUP_SQL`. A worker that finishes an OCR for a deleted agent finds its row gone at the ownership check
and writes nothing. Stored sidecars are ordinary files and follow the agent's or the knowledge base's own deletion. A
publication lives on its job, so the purge and the cascade remove it with the job and leave no result that names a file.

A job's checkpoint (`document_ocr_checkpoints`, at most one row per job, cascading with it) is deleted in the same statement
as every settlement (`done`, `empty`, `superseded`, `failed`, and a retry that fails the job) and, for jobs failed as
`attempt_limit`, by a second statement of the claim's transaction (it starts after the failed rows are locked, so it sees every
checkpoint an expired holder saved first, and a later save is fenced); a retry that returns the job to `pending` keeps it. The cascade from the job, by agent or
tenant deletion or by the purge, is only the backstop. A checkpoint is read and written by its job's claim token alone and
never looked up by digest, so it is never shared between jobs or scopes.

## Operations

The table belongs to `scripts/schema_baseline.sql`. A table made before publications gains their four columns and
check from one guarded upgrade there (`app/scripts/AGENTS.md`): its jobs are kept, and a `done` one has no publication,
so a read queues it again instead of trusting a name. Monitor
`/api/ready` on worker-capable processes, the oldest `pending` row, `running` rows past `lease_expires_at` (a worker died),
and `failed` rows by `last_error`. The OCR is CPU-bound: one worker process runs one job at a time, so throughput scales with
worker replicas. In local storage mode the guest write lock is a host-local flock, so the job must run on the host that holds
the agent directory, which the worker role does.
