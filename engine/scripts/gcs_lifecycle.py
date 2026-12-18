"""Check or apply the GCS lifecycle rules that expire noncurrent object versions under the engine's agents prefix."""

import argparse
import json
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Final, Protocol
from urllib.parse import quote

import httpx
from botocore.exceptions import ClientError, ConnectTimeoutError, EndpointConnectionError

from app.config import Settings, StorageBackendType, get_settings
from app.core.json_types import JsonObject, JsonValue, is_json_object, json_object_from_response
from app.services.storage_runtime.gcs_auth import GCSAuth
from app.services.storage_runtime.gcs_transport import GCSTransport
from app.services.storage_runtime.s3_types import client_error_operation, client_error_response
from scripts.s3_lifecycle import DEFAULT_DAYS, STATE_SNAPSHOT_NONCURRENT_DAYS, lifecycle_prefix, snapshot_prefix

# The conditions a rule may carry and still expire every noncurrent version under its prefixes; any other narrows it.
_COVERING_CONDITIONS: Final = frozenset({"isLive", "daysSinceNoncurrentTime", "matchesPrefix"})

EPILOG: Final = f"""\
The rules cover the engine's agents prefix, <GCS_PREFIX>/ (GCS_PREFIX normalised like the storage backend), and, within
{STATE_SNAPSHOT_NONCURRENT_DAYS} day, the agent state snapshots under <GCS_PREFIX>/state-snapshots/, which hold secrets. An empty GCS_PREFIX
means the whole bucket.

A prefix is covered when a rule is Delete with isLive=false whose only other conditions are daysSinceNoncurrentTime (at
most {STATE_SNAPSHOT_NONCURRENT_DAYS} for the snapshot prefix) and matchesPrefix, one entry of which is a prefix of it (no matchesPrefix covers every
key). Any other condition (age, numNewerVersions, matchesSuffix, matchesStorageClass, a date) narrows a rule and so does
not cover.

--check (the default) exits 0 when bucket versioning is off, as no rule is required then, or when both prefixes are
covered; exit 1 prints why a prefix is not.

--apply only adds. GCS rules have no IDs, so no rule is ever taken for this script's own: every rule already in the
bucket stays exactly as it is and in its place, repeats, other retentions and catch-all rules included. If no rule covers
<GCS_PREFIX>/ it appends Delete / isLive=false / daysSinceNoncurrentTime after --days (default {DEFAULT_DAYS}) / matchesPrefix
<GCS_PREFIX>/; then, if no rule (that one included) expires <GCS_PREFIX>/state-snapshots/ within {STATE_SNAPSHOT_NONCURRENT_DAYS} day, it appends the same
for that prefix with {STATE_SNAPSHOT_NONCURRENT_DAYS} day. --days sets only the retention of a rule being added, so a rerun with other days changes
nothing; edit a rule in the bucket to change its retention. With both prefixes covered nothing is written. The one PATCH
of the lifecycle carries ifMetagenerationMatch of the configuration it read, so a bucket that changed meanwhile is
refused (exit 2) and nothing is overwritten; run it again. Versioning and live objects are never changed and versioning
is not read, so --apply also works before versioning is turned on. A bucket answer whose versioning, lifecycle or
metageneration is not well formed is refused, never read as empty. With an empty GCS_PREFIX --apply refuses: the rule
would reach every object in the bucket, objects the engine does not own included.

GCS runs lifecycle rules asynchronously, about once a day, so a new rule acts within a day or two. A bucket with a
soft delete policy (the default, 7 days) keeps what a rule deletes, noncurrent versions included, until that retention
ends, and bills for it; this script does not change the policy.

Exit codes: 0 covered, versioning off, or applied; 1 not covered (--check); 2 unsupported settings (STORAGE_BACKEND is
not gcs, no GCS_BUCKET, --apply without a prefix), a GCS error, a malformed or changed bucket or a usage error.

IAM (the credentials of GCS_CREDENTIALS_FILE or Application Default Credentials): --check needs
storage.buckets.get; --apply needs storage.buckets.get and storage.buckets.update.
"""


class BucketTransport(Protocol):
    """The part of ``GCSTransport`` this script uses."""

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        content: bytes = b"",
        retry: bool = False,
    ) -> httpx.Response: ...


@dataclass(frozen=True, slots=True)
class Bucket:
    metageneration: str
    versioned: bool
    rules: list[JsonObject]


class Arguments(argparse.Namespace):
    check: bool = False
    apply: bool = False
    days: int | None = None


def _where(prefix: str) -> str:
    return f"under {prefix!r}" if prefix else "in the whole bucket"


def _rule(prefix: str, days: int) -> JsonObject:
    return {
        "action": {"type": "Delete"},
        "condition": {"isLive": False, "daysSinceNoncurrentTime": days, "matchesPrefix": [prefix]},
    }


def _applies(rule: JsonObject, prefix: str, within_days: int | None) -> bool:
    """Whether ``rule`` expires every noncurrent version under ``prefix``, within ``within_days`` when given."""
    action, condition = rule.get("action"), rule.get("condition")
    if not (is_json_object(action) and action.get("type") == "Delete" and is_json_object(condition)):
        return False
    if condition.get("isLive") is not False or not set(condition) <= _COVERING_CONDITIONS:
        return False
    prefixes = condition.get("matchesPrefix", [""])
    if not isinstance(prefixes, list) or not any(isinstance(p, str) and prefix.startswith(p) for p in prefixes):
        return False
    days = condition.get("daysSinceNoncurrentTime", 0)
    return isinstance(days, int) and not isinstance(days, bool) and (within_days is None or days <= within_days)


def covers(rules: Sequence[JsonObject], prefix: str, *, within_days: int | None = None) -> str | None:
    """None when a rule expires noncurrent versions of every key under ``prefix``, else why none does.

    With ``within_days`` the rule must also expire them within that many days.
    """
    if any(_applies(rule, prefix, within_days) for rule in rules):
        return None
    if within_days is not None:
        return f"no rule expires every noncurrent version {_where(prefix)} within {within_days} day(s)"
    return (
        f"no rule expires every noncurrent version {_where(prefix)}: each is limited to a narrower prefix or condition"
    )


def merge(rules: Sequence[JsonObject], prefix: str, days: int) -> list[JsonObject]:
    """``rules`` untouched, then what is still missing: the agent rule unless one covers ``prefix``, and the snapshot
    rule unless one, the agent rule just added included, expires the snapshot prefix within a day.

    GCS rules have no IDs, so no existing rule is judged to be this script's: none is replaced, reordered or removed.
    """
    merged = list(rules)
    if covers(merged, prefix) is not None:
        merged.append(_rule(prefix, days))
    snapshots = snapshot_prefix(prefix)
    if covers(merged, snapshots, within_days=STATE_SNAPSHOT_NONCURRENT_DAYS) is not None:
        merged.append(_rule(snapshots, STATE_SNAPSHOT_NONCURRENT_DAYS))
    return merged


def _bucket_path(bucket: str) -> str:
    return f"/storage/v1/b/{quote(bucket, safe='')}"


def _read(transport: BucketTransport, bucket: str) -> Bucket:
    """The bucket's metageneration, versioning and lifecycle rules.

    An answer that is not a well formed bucket is refused, so a misread rule list is never taken for an empty one.
    """
    response = transport.request(
        "GET", _bucket_path(bucket), params={"fields": "metageneration,versioning,lifecycle"}, retry=True
    )
    body = json_object_from_response(response)
    metageneration, versioning, lifecycle = (
        body.get("metageneration"),
        body.get("versioning", {}),
        body.get("lifecycle", {}),
    )
    enabled = versioning.get("enabled", False) if is_json_object(versioning) else None
    listed: JsonValue = lifecycle.get("rule", []) if is_json_object(lifecycle) else None
    rules = [rule for rule in listed if is_json_object(rule)] if isinstance(listed, list) else []
    if (
        isinstance(metageneration, str)
        and metageneration.isdecimal()
        and isinstance(enabled, bool)
        and isinstance(listed, list)
        and len(rules) == len(listed)
    ):
        return Bucket(metageneration, enabled, rules)
    raise OSError("GCS returned an invalid bucket")


def check(transport: BucketTransport, bucket: str, prefix: str) -> int:
    current = _read(transport, bucket)
    if not current.versioned:
        print("OK: bucket versioning is off, so no lifecycle rule is required")
        return 0
    snapshots = snapshot_prefix(prefix)
    missing = [
        reason
        for reason in (
            covers(current.rules, prefix),
            covers(current.rules, snapshots, within_days=STATE_SNAPSHOT_NONCURRENT_DAYS),
        )
        if reason is not None
    ]
    for reason in missing:
        print(f"FAIL: bucket versioning is on and {reason}; run with --apply to add the missing rules")
    if missing:
        return 1
    print(
        f"OK: bucket versioning is on and rules expire noncurrent versions {_where(prefix)} and those {_where(snapshots)} "
        f"within {STATE_SNAPSHOT_NONCURRENT_DAYS} day"
    )
    return 0


def apply(transport: BucketTransport, bucket: str, prefix: str, days: int) -> int:
    current = _read(transport, bucket)
    merged = merge(current.rules, prefix, days)
    added = merged[len(current.rules) :]
    if not added:
        print(
            f"Nothing to add: rules already expire noncurrent versions {_where(prefix)} and those "
            f"{_where(snapshot_prefix(prefix))} within {STATE_SNAPSHOT_NONCURRENT_DAYS} day"
        )
        return 0
    _ = transport.request(
        "PATCH",
        _bucket_path(bucket),
        params={"ifMetagenerationMatch": current.metageneration},
        headers={"Content-Type": "application/json"},
        content=json.dumps({"lifecycle": {"rule": merged}}, separators=(",", ":")).encode(),
    )
    for rule in added:
        print(f"Added: {json.dumps(rule, separators=(',', ':'))}")
    return 0


def _unsupported(settings: Settings) -> str | None:
    if StorageBackendType(settings.STORAGE_BACKEND) is not StorageBackendType.GCS:
        return "STORAGE_BACKEND is not gcs, so there is no bucket to manage"
    if not settings.GCS_BUCKET:
        return "GCS_BUCKET is empty"
    return None


def new_transport(settings: Settings) -> BucketTransport:
    """The transport the storage backend builds for these settings."""
    return GCSTransport(GCSAuth(credentials_file=settings.GCS_CREDENTIALS_FILE), settings.GCS_MAX_POOL_CONNECTIONS)


def _describe(failure: ClientError | EndpointConnectionError | ConnectTimeoutError | OSError) -> str:
    if isinstance(failure, ClientError):
        response = client_error_response(failure)
        status = response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        if status == 412:
            return "the bucket changed after it was read; nothing was written, run again"
        error = response.get("Error", {})
        return f"GCS {client_error_operation(failure)} failed: {error.get('Code', '')} {error.get('Message', '')}"
    if isinstance(failure, OSError):
        return str(failure)
    return "could not reach Google Cloud Storage"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m scripts.gcs_lifecycle",
        description=__doc__,
        epilog=EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    mode = parser.add_mutually_exclusive_group()
    _ = mode.add_argument("--check", action="store_true", help="report whether rules are missing (the default)")
    _ = mode.add_argument(
        "--apply",
        action="store_true",
        help="append the missing rules to the bucket's lifecycle, changing no rule already there",
    )
    _ = parser.add_argument(
        "--days",
        type=int,
        help=f"with --apply: days a noncurrent version is kept by a rule it adds (default {DEFAULT_DAYS})",
    )
    args = parser.parse_args(argv, namespace=Arguments())
    if args.days is not None and not args.apply:
        parser.error("--days needs --apply")
    if args.days is not None and args.days < 1:
        parser.error("--days must be at least 1")
    settings = get_settings()
    prefix = lifecycle_prefix(settings.GCS_PREFIX)
    problem = _unsupported(settings)
    if problem is None and args.apply and not prefix:
        problem = "GCS_PREFIX is empty, so the rule would reach every object in the bucket; set a prefix first"
    if problem is not None:
        print(f"error: {problem}", file=sys.stderr)
        return 2
    try:
        transport = new_transport(settings)
        if args.apply:
            return apply(transport, settings.GCS_BUCKET, prefix, args.days or DEFAULT_DAYS)
        return check(transport, settings.GCS_BUCKET, prefix)
    except (ClientError, EndpointConnectionError, ConnectTimeoutError, OSError) as failure:
        print(f"error: {_describe(failure)}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
