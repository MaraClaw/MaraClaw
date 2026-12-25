# Cloudflare R2 storage

Set `STORAGE_BACKEND=cloudflare-r2` to store files, workspace mirrors and recovery snapshots in a private R2 bucket. The engine uses the S3-compatible API with SigV4 and region `auto`. It does not need AWS credentials.

## Setup

1. Create a private bucket. Leave public access via `r2.dev` and custom domains off. Start with an empty prefix and let only this deployment write to it. Keep the bucket and prefix stable: changing the backend does **not** migrate existing objects or rebuild the [quota ledger](managed-storage-quota.md#scope).
2. Create an [R2 API token](https://developers.cloudflare.com/r2/api/tokens/) with **Object Read & Write** scoped to the bucket. Use the **Access Key ID** and **Secret Access Key** Cloudflare displays, not the bearer token.
3. Set the same values for the API and every worker. For `engine/start-from-docker.sh`, uncomment the relevant lines in `engine/.env`. The launcher forwards only uncommented assignments. Keep credentials out of the repository and container image.

```dotenv
STORAGE_BACKEND=cloudflare-r2
R2_ACCOUNT_ID=your-account-id
R2_BUCKET=my-maraclaw-agents
R2_ACCESS_KEY_ID=your-access-key-id
R2_SECRET_ACCESS_KEY=your-secret-access-key
```

Use the bare bucket name (3–63 lowercase letters, digits or hyphens, no leading or trailing hyphen). Missing credentials, a missing bucket or an invalid endpoint prevent backend creation even with local fallback enabled.

## Endpoint and credentials

`R2_ACCOUNT_ID` selects `https://<account-id>.r2.cloudflarestorage.com`. For a [jurisdiction-restricted bucket](https://developers.cloudflare.com/r2/reference/data-location/#using-jurisdictions-with-the-s3-api), set `R2_ENDPOINT_URL` instead, for example `https://<account-id>.eu.r2.cloudflarestorage.com`. The `us` and `fedramp` jurisdiction endpoints are also accepted. Use the HTTPS S3 API origin without a bucket path, query, custom domain or `r2.dev` hostname. If you supply both settings, the account must match.

| Optional setting | Default | Meaning |
| --- | --- | --- |
| `R2_PREFIX` | `agents` | Object key prefix owned by this deployment. |
| `R2_PRESIGN_TTL_SECONDS` | `3600` | Signed download lifetime in seconds, from 1 to 604800. |
| `R2_MAX_POOL_CONNECTIONS` | `50` | Maximum HTTP pool size, at least 1. |
| `R2_THREAD_LANE_SIZE` | `32` | Storage threads, at least 1. The pool size caps the effective thread count. |

The file backend uses `R2_*` independently of `S3_*` and `GCS_*`. The optional [search analytics exporter](web-search-analytics.md) still uses `ANALYTICS_S3_BUCKET` or `S3_BUCKET` and its own `S3_*` configuration.

## Signed URLs

Downloads redirect to a complete signed URL on the R2 origin, not the relative `/minio/` path used for a custom S3 endpoint. [Share links](workspace-mirror.md) request a 60-second download URL. Anyone with a signed URL can use it until it expires.

## Writes, versions and deletes

- Creation uses `If-None-Match: *`. A guarded copy sends `x-amz-copy-source-if-match` and, when required, Cloudflare's `cf-copy-destination-if-match` or `cf-copy-destination-if-none-match` header. R2 checks the source and destination separately. See [Cloudflare's conditional operations](https://developers.cloudflare.com/r2/api/s3/conditional-operations/) for the beta destination conditions.
- R2 returns an `x-amz-version-id` when it stores an object, but it keeps no versions and later reads do not repeat that ID. The engine ignores the ID and identifies an object by its ETag.
- R2 does not document per-key ETag checks for `DeleteObjects`. For a conditional batch the engine holds exclusive [ledger claims](managed-storage-quota.md), checks each claimed object's ETag with `HEAD`, and sends only matching keys. **Do not allow other writers under the prefix**: R2 cannot protect the gap between that check and deletion. Conditional batches outside the managed agent namespace are refused because they have no ledger claims.
- Changed, missing and held keys keep their charge. Only confirmed deletes are refunded. If the provider does not answer, only submitted keys remain blocked pending reconciliation.

## Mirror, fallback and snapshots

The [workspace mirror](workspace-mirror.md) can populate the prefix from in-scope files on existing guest disks. This is not a remote-to-remote migration. With local fallback enabled, writes go to R2 and deletes reach both stores. Reading a local file promotes it to R2 only when mirroring is off.

[State snapshots](agent-state-snapshots.md) live under `<R2_PREFIX>/state-snapshots/<agent-id>/` and contain secrets. The engine does not encrypt them client-side. R2 [encrypts objects at rest](https://developers.cloudflare.com/r2/reference/data-security/); restrict bucket access to the engine.

## Retention, lifecycle and locks

R2 has no S3 noncurrent-version lifecycle. Neither `scripts/s3_lifecycle.py` nor `scripts/gcs_lifecycle.py` applies; both exit 2 in this mode. Do not expire current objects or lock the bucket. Expiry bypasses the ledger, and locks prevent the engine from overwriting or deleting objects.
