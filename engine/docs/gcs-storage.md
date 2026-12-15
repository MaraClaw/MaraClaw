# Google Cloud Storage backend

`STORAGE_BACKEND=gcs` keeps agent files in a Google Cloud Storage bucket, through Google's native APIs (JSON for listings and writes, XML for object reads) with the engine's own HTTP client, not the S3-compatible interoperability endpoint. It is a third backend beside `local` and `s3`: the `S3_*` settings are not read when `gcs` is selected, and nothing here changes how `local` or `s3` behave. Code: `app/services/storage_runtime/gcs*.py` (`ManagedGCSStorageBackend` in `gcs.py`), selected by `facade.py`. No Google project ID is configured; the bucket name is the only address.

## Setup

1. Create a private bucket that this deployment alone writes to: uniform bucket-level access on, public access prevention enforced, no other writers. Under the prefix `GCS_PREFIX` (default `agents`) the engine owns every object, as it does under `S3_PREFIX`: start with an empty prefix, keep the bucket and prefix stable, and let nothing else create, replace or delete objects there ([exclusive ownership](managed-storage-quota.md#scope)). Changing `STORAGE_BACKEND` migrates nothing, and no S3-to-GCS migration exists. With the default `STORAGE_LOCAL_FALLBACK_ENABLED` and `WORKSPACE_MIRROR_ENABLED`, existing guest directories on the host can still fill the new prefix, because the [workspace mirror](workspace-mirror.md) pushes their in-scope files and the byte ledger charges them as they land. The ledger has no rows for objects it did not write.
2. Grant the engine's identity `roles/storage.objectUser` on the bucket. The engine needs four object permissions and no bucket or project role: `storage.objects.get`, `list`, `create` and `delete` (an overwrite needs both create and delete).
3. Set the variables below in `engine/.env` (`GCS_BUCKET` is required) and start the engine.

| Setting | Default | Meaning |
| --- | --- | --- |
| `GCS_BUCKET` | empty | Required. The bare bucket name, with no `gs://` and no path. A blank or malformed name is refused when the backend is first created. |
| `GCS_PREFIX` | `agents` | Key prefix for everything the engine stores. |
| `GCS_CREDENTIALS_FILE` | empty | Path to a service-account JSON file, never its contents. Empty means Application Default Credentials. |
| `GCS_SIGNING_SERVICE_ACCOUNT` | empty | Optional service-account email that signs download URLs through the IAM `signBlob` call (see below). |
| `GCS_PRESIGN_TTL_SECONDS` | `3600` | Signed-URL lifetime, 1 to 604800. A value outside the range fails settings validation. Share links always ask for 60. |
| `GCS_MAX_POOL_CONNECTIONS` | `50` | HTTP connections in the pool. |
| `GCS_THREAD_LANE_SIZE` | `32` | Threads of the storage lane that runs blocking GCS calls, never more than `GCS_MAX_POOL_CONNECTIONS`. |

## Credentials

With `GCS_CREDENTIALS_FILE` empty the engine uses Application Default Credentials: `GOOGLE_APPLICATION_CREDENTIALS`, the identity attached to the host (a GCE or GKE workload identity, through the metadata server) or a `gcloud` login. Prefer an attached identity where one exists, since then there is no key file at all.

A key file must stay out of the image. `engine/` is the Docker build context and `COPY . .` takes everything `.dockerignore` does not exclude (`.env` files, caches and connector build output), so keep the file outside `engine/` and mount it read-only where the container's `maraclaw` user can read it.

## Docker launcher

`engine/start-from-docker.sh` sources `.env` and forwards each uncommented `KEY=` line to the container as `-e KEY`. A commented `# GCS_BUCKET=` line is not forwarded, and a variable exported only in your shell (a `GOOGLE_APPLICATION_CREDENTIALS` for example) is not forwarded either, so write it in `.env`. Anything after `--` goes to `docker run`, which is how a key file is mounted:

```bash
# engine/.env
STORAGE_BACKEND=gcs
GCS_BUCKET=my-maraclaw-agents
GCS_CREDENTIALS_FILE=/run/secrets/gcs-sa.json

# from engine/
./start-from-docker.sh -- -v /etc/maraclaw/gcs-sa.json:/run/secrets/gcs-sa.json:ro
```

`GCS_CREDENTIALS_FILE` is a path inside the container. With an attached identity there is nothing to mount.

## Signed URLs, or the engine's own stream

Downloads and [share links](workspace-mirror.md) redirect to a V4 signed URL when the engine's credentials can sign, and otherwise the engine streams the object itself, pinned to one version and relayed as the client reads.

- A service-account key (`GCS_CREDENTIALS_FILE`, or one found through Application Default Credentials) signs locally.
- Other credentials (a metadata-server identity, a user login) cannot sign. They sign only through the IAM Credentials `signBlob` call, as the account in `GCS_SIGNING_SERVICE_ACCOUNT`. When it is set it also wins over a local key, and the engine asks for the broader `cloud-platform` scope, because the IAM call needs it.
- That takes two grants. The principal the engine runs as needs `iam.serviceAccounts.signBlob` on the signer account named in `GCS_SIGNING_SERVICE_ACCOUNT`, and the IAM Service Account Credentials API must be enabled in the signer's project. The signer account needs `storage.objects.get` on the bucket, because a signed URL carries its access. Grant the first on that one account, never project-wide; `roles/iam.serviceAccountTokenCreator` on the account works but is broader than a custom role holding only `signBlob`. The engine's principal needs `signBlob` on itself only when it is the signer.
- With neither a signing key nor a signing account the answer is the stream, not an error. A signature Google refuses is an error, never a silent fallback to the stream.

Keep the lifetime short: a signed URL is a bearer credential until it expires.

## Versions, writes and reads

Each object's generation number is both its version token and its ETag; no `VersionId` is ever reported. Writes and the engine's own reads are pinned to it:

- A creation sends `ifGenerationMatch=0`, so an occupied key is a conflict and the winner is never replaced.
- A version-conditional overwrite or delete sends `ifGenerationMatch` with the generation it read, so Google compares it, not a read that can go stale before the send. Batched deletes carry each key's generation, and a server-side copy pins the source generation and, when the caller names the destination it may replace, the destination's (`ifGenerationMatch`, 0 for absence) on every rewrite round. A version whose token is no generation (a local file's SHA-256, as the unpromoted fallback reports a legacy-only file) matches no object: a batch delete leaves it alone and a copy answers a gone source or a destination conflict, without a request.
- The engine's own reads send the generation with the GET: workspace-mirror pulls, state-snapshot restores, and the streamed fallback of downloads and share links. An object replaced in between is a change error, never bytes of another version. A signed URL is not pinned: the browser that follows it gets whatever the live object is at that moment.
- Writes and deletes are sent once and never retried. Listings and object reads retry transient failures before the first byte of a response.
- The engine lists and reads live objects only; it never asks for a noncurrent version.

The byte ledger, the 413/507/503 contract and ambiguous outcomes are the S3 backend's, unchanged, and every agent key under `GCS_PREFIX` is metered ([managed-storage-quota.md](managed-storage-quota.md)).

## Mirror, fallback and snapshots

The [workspace mirror](workspace-mirror.md), share links and [agent state snapshots](agent-state-snapshots.md) work on whatever remote primary store `get_storage_backend()` returns, so with `gcs` they behave as they do with S3, with their objects under `<GCS_PREFIX>/` (snapshots in `<GCS_PREFIX>/state-snapshots/<agent id>/`). `STORAGE_LOCAL_FALLBACK_ENABLED` keeps its meaning: writes go to the GCS primary only, deletes hit both sides and the facade passes `promote=not WORKSPACE_MIRROR_ENABLED`. Snapshot archives hold secrets. Cloud Storage encrypts objects at rest by default, so the requirement that remains is the private bucket from step 1, with access for the engine's principal only.

## Not the same as the S3 settings

- S3 credentials and endpoint. `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY`, `S3_ENDPOINT_URL` and the rest are ignored under `STORAGE_BACKEND=gcs`. Pointing `STORAGE_BACKEND=s3` at `storage.googleapis.com` with interoperability (HMAC) keys is not this backend: atomic creation is refused there (`AtomicCreateUnsupportedError`) and `scripts/s3_lifecycle.py` exits 2 for it, as it does under `STORAGE_BACKEND=gcs`. Use `gcs`.
- Search analytics exporter. `app/services/tavily/export.py` writes `web_search_events` batches through its own boto3 S3 client, to `ANALYTICS_S3_BUCKET` or, when that is empty, `S3_BUCKET`, with the `S3_*` credentials and endpoint. It never reads `GCS_*` and cannot write to GCS. Events are marked for export only when `WEB_SEARCH_ANALYTICS_EXPORT_ENABLED=true` (default `false`) and a bucket is set, so a leftover `S3_BUCKET` alone does not start it ([web-search-analytics.md](web-search-analytics.md)).

## Noncurrent versions, soft delete and retention

The ledger counts current objects only, so noncurrent versions (with Object Versioning on) and soft-deleted objects (a retention window Google enables by default on new buckets, billed until it ends) are never metered. The engine never changes bucket settings and its runtime identity needs no bucket-management permission. `scripts/s3_lifecycle.py` does not apply to GCS; `scripts/gcs_lifecycle.py` is the operator tool, run from `engine/` with an identity of its own:

```bash
uv run --locked python -m scripts.gcs_lifecycle --check              # read-only, the default
uv run --locked python -m scripts.gcs_lifecycle --apply [--days 30]  # add what is missing
```

- `--check` reports whether the noncurrent-version rules are in place and changes nothing. It needs `storage.buckets.get`.
- `--apply` adds only the missing rules that expire noncurrent versions: under `GCS_PREFIX/` after `--days` (default 30) and under `GCS_PREFIX/state-snapshots/` after 1 day. It needs `storage.buckets.get` and `storage.buckets.update`, and it refuses an empty `GCS_PREFIX`.
- With versioning off the script requires no rule. That does not prove the bucket holds no earlier revisions: versions kept from a time versioning was on stay until a rule or an operator removes them.
- Soft delete is separate and the script leaves it alone. Shorten or turn it off with `gcloud storage buckets update --soft-delete-duration` if its cost matters.
- Never add a rule that can expire current objects (any rule without `isLive: false`, an `age` rule for example). The engine would see files vanish that it never deleted, which breaks its exclusive ownership of the prefix.

## Tests

`tests/test_gcs_{auth,client,conditional,facade,reads,transport}.py` run offline against a fake HTTP transport; no test calls Google.
