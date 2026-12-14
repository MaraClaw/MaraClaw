"""``scripts.gcs_lifecycle``: the pure rule logic first, then the script against a fake bucket JSON API."""

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field

import httpx
import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from scripts.gcs_lifecycle import covers, main, merge

from app.config import get_settings
from app.core.json_types import JsonObject, JsonValue
from scripts import gcs_lifecycle

PREFIX = "agents/"
SNAPSHOT_PREFIX = "agents/state-snapshots/"


def rule(condition: JsonObject, action: str = "Delete") -> JsonObject:
    return {"action": {"type": action}, "condition": condition}


def own_rule(prefix: str, days: int) -> JsonObject:
    return rule({"isLive": False, "daysSinceNoncurrentTime": days, "matchesPrefix": [prefix]})


COVERING: dict[str, JsonObject] = {
    "prefix": own_rule(PREFIX, 30),
    "one-of-the-prefixes": rule({"isLive": False, "daysSinceNoncurrentTime": 30, "matchesPrefix": ["tmp/", PREFIX]}),
    "shorter-prefix": rule({"isLive": False, "daysSinceNoncurrentTime": 30, "matchesPrefix": ["agen"]}),
    "whole-bucket": rule({"isLive": False, "daysSinceNoncurrentTime": 1}),
    "no-days": rule({"isLive": False, "matchesPrefix": [PREFIX]}),
}

NOT_COVERING: dict[str, JsonObject] = {
    "not-restricted-to-noncurrent": rule({"daysSinceNoncurrentTime": 30, "matchesPrefix": [PREFIX]}),
    "live-versions": rule({"isLive": True, "age": 30, "matchesPrefix": [PREFIX]}),
    "other-prefix": own_rule("other/", 30),
    "narrower-prefix": own_rule("agents/one/", 30),
    "suffix": rule({"isLive": False, "daysSinceNoncurrentTime": 30, "matchesSuffix": [".log"]}),
    "newer-versions-kept": rule({"isLive": False, "daysSinceNoncurrentTime": 30, "numNewerVersions": 3}),
    "age-too": rule({"isLive": False, "daysSinceNoncurrentTime": 30, "age": 90}),
    "other-action": rule({"isLive": False, "daysSinceNoncurrentTime": 30}, action="SetStorageClass"),
    "prefixes-not-a-list": rule({"isLive": False, "daysSinceNoncurrentTime": 30, "matchesPrefix": PREFIX}),
    "days-not-a-number": rule({"isLive": False, "daysSinceNoncurrentTime": "30", "matchesPrefix": [PREFIX]}),
}

FOREIGN: list[JsonObject] = [rule({"age": 1, "matchesPrefix": ["tmp/"]}), rule({"age": 90}, action="SetStorageClass")]

# Rules that already expire both prefixes, repeats and different retentions included.
COVERED: dict[str, list[JsonObject]] = {
    "whole-bucket": [COVERING["whole-bucket"]],
    "prefix-for-a-day": [own_rule(PREFIX, 1)],
    "both-rules": [own_rule(PREFIX, 30), own_rule(SNAPSHOT_PREFIX, 1)],
    "repeated": [own_rule(PREFIX, 7), own_rule(PREFIX, 7), own_rule(SNAPSHOT_PREFIX, 1), own_rule(SNAPSHOT_PREFIX, 1)],
}

MALFORMED: dict[str, JsonObject] = {
    "lifecycle-a-string": {"lifecycle": "rules"},
    "rules-a-string": {"lifecycle": {"rule": "rules"}},
    "rule-a-string": {"lifecycle": {"rule": ["rule"]}},
    "versioning-a-string": {"versioning": "on"},
    "versioning-enabled-a-string": {"versioning": {"enabled": "yes"}},
    "no-metageneration": {"metageneration": None},
    "metageneration-not-a-number": {"metageneration": "x"},
}


@pytest.mark.parametrize("candidate", list(COVERING.values()), ids=list(COVERING))
def test_covers_returns_none_when_a_rule_expires_the_prefix(candidate):
    assert covers([candidate], PREFIX) is None


@pytest.mark.parametrize("candidate", list(NOT_COVERING.values()), ids=list(NOT_COVERING))
def test_covers_gives_a_reason_when_the_rule_does_not_apply_to_every_noncurrent_version_of_the_prefix(candidate):
    assert covers([candidate], PREFIX) is not None


def test_covers_gives_a_reason_without_rules_and_needs_only_one_covering_rule():
    assert covers([], PREFIX) is not None
    assert covers([NOT_COVERING["other-prefix"], COVERING["prefix"]], PREFIX) is None


def test_covers_within_days_needs_an_expiration_that_short():
    assert covers([COVERING["prefix"]], SNAPSHOT_PREFIX) is None
    assert covers([COVERING["prefix"]], SNAPSHOT_PREFIX, within_days=1) is not None
    assert covers([own_rule(SNAPSHOT_PREFIX, 2)], SNAPSHOT_PREFIX, within_days=1) is not None
    assert covers([own_rule(SNAPSHOT_PREFIX, 1)], SNAPSHOT_PREFIX, within_days=1) is None
    assert covers([COVERING["whole-bucket"]], SNAPSHOT_PREFIX, within_days=1) is None
    assert covers([COVERING["no-days"]], PREFIX, within_days=1) is None


def test_merge_keeps_foreign_rules_unchanged_and_in_order_and_appends_what_is_missing():
    assert merge(FOREIGN, PREFIX, 30) == [*FOREIGN, own_rule(PREFIX, 30), own_rule(SNAPSHOT_PREFIX, 1)]


def test_merge_never_replaces_reorders_or_drops_a_rule_even_a_repeat_of_the_shape_it_writes():
    existing = [own_rule(PREFIX, 7), FOREIGN[0], own_rule(SNAPSHOT_PREFIX, 3), own_rule(PREFIX, 9)]

    assert merge(existing, PREFIX, 30) == [*existing, own_rule(SNAPSHOT_PREFIX, 1)]


def test_merge_does_not_take_a_look_alike_for_coverage():
    look_alikes = [NOT_COVERING["other-prefix"], NOT_COVERING["age-too"]]

    assert merge(look_alikes, PREFIX, 30) == [*look_alikes, own_rule(PREFIX, 30), own_rule(SNAPSHOT_PREFIX, 1)]


def test_merge_is_idempotent_and_covers_what_it_writes():
    merged = merge(FOREIGN, PREFIX, 30)

    assert merge(merged, PREFIX, 30) == merged
    assert covers(merged, PREFIX) is None
    assert covers(merged, SNAPSHOT_PREFIX, within_days=1) is None


def refusal(status: int, method: str) -> ClientError:
    return ClientError({"Error": {"Code": str(status)}, "ResponseMetadata": {"HTTPStatusCode": status}}, method)


@dataclass
class Call:
    method: str
    params: dict[str, str]
    headers: dict[str, str]
    content: bytes


@dataclass
class FakeBucket:
    """The one bucket's JSON API: GET answers its metadata, PATCH honours ifMetagenerationMatch as GCS does."""

    versioning: bool | None = True
    rules: list[JsonObject] = field(default_factory=list)
    metageneration: int = 1
    payload: JsonObject = field(default_factory=dict)
    failures: dict[str, Exception] = field(default_factory=dict)
    before_patch: Callable[[], None] | None = None
    calls: list[Call] = field(default_factory=list)

    def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        content: bytes = b"",
        retry: bool = False,
    ) -> httpx.Response:
        assert not retry or method == "GET"
        call = Call(method, dict(params or {}), dict(headers or {}), content)
        self.calls.append(call)
        if method in self.failures:
            raise self.failures[method]
        assert path == "/storage/v1/b/bucket"
        if method == "PATCH":
            if self.before_patch is not None:
                self.before_patch()
            if call.params.get("ifMetagenerationMatch") != str(self.metageneration):
                raise refusal(412, method)
            self.rules = json.loads(content)["lifecycle"]["rule"]
            self.metageneration += 1
        return httpx.Response(200, json=self.metadata())

    def metadata(self) -> JsonObject:
        body: JsonObject = {"kind": "storage#bucket", "name": "bucket", "metageneration": str(self.metageneration)}
        if self.versioning is not None:
            body["versioning"] = {"enabled": self.versioning}
        if self.rules:
            body["lifecycle"] = {"rule": list[JsonValue](self.rules)}
        return {**body, **self.payload}

    def methods(self) -> list[str]:
        return [call.method for call in self.calls]


def point_settings(monkeypatch: pytest.MonkeyPatch, bucket: FakeBucket, **overrides: str) -> None:
    fields = {"STORAGE_BACKEND": "gcs", "GCS_BUCKET": "bucket", "GCS_PREFIX": "agents", **overrides}
    settings = get_settings().model_copy(update=fields)
    monkeypatch.setattr(gcs_lifecycle, "get_settings", lambda: settings)
    monkeypatch.setattr(gcs_lifecycle, "new_transport", lambda _settings: bucket)


@pytest.fixture
def bucket(monkeypatch: pytest.MonkeyPatch) -> FakeBucket:
    fake = FakeBucket()
    point_settings(monkeypatch, fake)
    return fake


@pytest.mark.parametrize("versioning", [None, False], ids=["unset", "disabled"])
def test_check_passes_without_versioning_and_writes_nothing(bucket, versioning):
    bucket.versioning = versioning

    assert main(["--check"]) == 0
    assert bucket.methods() == ["GET"]


def test_check_then_apply_then_check_keeps_foreign_rules(bucket):
    bucket.rules = list(FOREIGN)

    assert main([]) == 1
    assert main(["--check"]) == 1
    assert main(["--apply"]) == 0
    assert main(["--check"]) == 0

    assert bucket.rules == [*FOREIGN, own_rule(PREFIX, 30), own_rule(SNAPSHOT_PREFIX, 1)]
    assert bucket.methods() == ["GET", "GET", "GET", "PATCH", "GET"]


def test_check_fails_and_names_the_prefix_when_snapshot_versions_outlive_a_day(bucket, capsys):
    bucket.rules = [COVERING["prefix"]]

    assert main(["--check"]) == 1

    assert SNAPSHOT_PREFIX in capsys.readouterr().out


@pytest.mark.parametrize("existing", list(COVERED.values()), ids=list(COVERED))
@pytest.mark.parametrize("argv", [["--check"], ["--apply"], ["--apply", "--days", "3"]])
def test_a_covered_bucket_passes_and_is_never_written(bucket, existing, argv):
    bucket.rules = list(existing)

    assert main(argv) == 0

    assert bucket.methods() == ["GET"]
    assert bucket.rules == existing


def test_apply_patches_only_the_lifecycle_under_the_metageneration_it_read(bucket):
    bucket.versioning = None
    bucket.metageneration = 7

    assert main(["--apply"]) == 0

    patch = bucket.calls[-1]
    assert patch.method == "PATCH"
    assert patch.params == {"ifMetagenerationMatch": "7"}
    assert patch.headers == {"Content-Type": "application/json"}
    assert json.loads(patch.content) == {"lifecycle": {"rule": [own_rule(PREFIX, 30), own_rule(SNAPSHOT_PREFIX, 1)]}}


@pytest.mark.parametrize("days", [7, 30, 90])
def test_apply_keeps_an_existing_prefix_rule_and_adds_only_the_missing_snapshot_rule(bucket, days):
    bucket.rules = [FOREIGN[0], own_rule(PREFIX, days)]

    assert main(["--apply", "--days", "30"]) == 0

    assert bucket.rules == [FOREIGN[0], own_rule(PREFIX, days), own_rule(SNAPSHOT_PREFIX, 1)]
    assert bucket.methods() == ["GET", "PATCH"]
    assert bucket.calls[-1].params == {"ifMetagenerationMatch": "1"}


def test_apply_again_with_other_days_writes_nothing_and_keeps_the_first_retention(bucket):
    assert main(["--apply", "--days", "7"]) == 0
    assert main(["--apply"]) == 0
    assert main(["--apply", "--days", "14"]) == 0

    assert bucket.rules == [own_rule(PREFIX, 7), own_rule(SNAPSHOT_PREFIX, 1)]
    assert bucket.methods() == ["GET", "PATCH", "GET", "GET"]


def test_apply_writes_nothing_when_the_bucket_changed_since_it_was_read(bucket, capsys):
    concurrent = rule({"age": 7, "matchesPrefix": ["scratch/"]})

    def another_operator() -> None:
        bucket.rules = [*bucket.rules, concurrent]
        bucket.metageneration += 1

    bucket.before_patch = another_operator

    assert main(["--apply"]) == 2

    assert bucket.rules == [concurrent]
    assert "changed" in capsys.readouterr().err


@pytest.mark.parametrize("payload", list(MALFORMED.values()), ids=list(MALFORMED))
@pytest.mark.parametrize("argv", [["--check"], ["--apply"]])
def test_a_malformed_bucket_is_refused_instead_of_read_as_empty(bucket, capsys, payload, argv):
    bucket.payload = payload

    assert main(argv) == 2

    assert bucket.methods() == ["GET"]
    assert capsys.readouterr().err


@pytest.mark.parametrize("configured", ["agents", "/agents/", "agents//", "a/../agents"])
def test_the_prefix_is_normalised_like_the_storage_backend(bucket, monkeypatch, configured):
    point_settings(monkeypatch, bucket, GCS_PREFIX=configured)

    assert main(["--apply"]) == 0

    assert bucket.rules == [own_rule(PREFIX, 30), own_rule(SNAPSHOT_PREFIX, 1)]


def test_check_with_an_empty_prefix_wants_a_whole_bucket_rule(bucket, monkeypatch):
    point_settings(monkeypatch, bucket, GCS_PREFIX="")
    bucket.rules = [COVERING["prefix"]]
    assert main(["--check"]) == 1

    bucket.rules = [COVERING["whole-bucket"]]
    assert main(["--check"]) == 0


def test_apply_refuses_an_empty_prefix_so_it_never_covers_the_whole_bucket(bucket, monkeypatch, capsys):
    point_settings(monkeypatch, bucket, GCS_PREFIX=" ")

    assert main(["--apply"]) == 2

    assert capsys.readouterr().err
    assert bucket.calls == []


@pytest.mark.parametrize(
    "overrides",
    [{"STORAGE_BACKEND": "local"}, {"STORAGE_BACKEND": "s3"}, {"GCS_BUCKET": ""}],
    ids=["local-storage", "s3-storage", "no-bucket"],
)
@pytest.mark.parametrize("argv", [["--check"], ["--apply"]])
def test_unsupported_settings_exit_2_without_touching_the_provider(bucket, monkeypatch, capsys, overrides, argv):
    point_settings(monkeypatch, bucket, **overrides)

    assert main(argv) == 2

    assert capsys.readouterr().err
    assert bucket.calls == []


@pytest.mark.parametrize(
    ("argv", "method", "failure", "printed"),
    [
        (["--check"], "GET", refusal(403, "GET"), "403"),
        (["--apply"], "PATCH", refusal(403, "PATCH"), "403"),
        (["--check"], "GET", EndpointConnectionError(endpoint_url="https://storage.googleapis.com"), "reach"),
        (["--apply"], "PATCH", OSError("GCS transport failed: ReadTimeout"), "ReadTimeout"),
    ],
    ids=["check-get", "apply-patch", "unreachable", "transport-failure"],
)
def test_a_provider_error_exits_2_and_says_what_failed(bucket, capsys, argv, method, failure, printed):
    bucket.failures[method] = failure

    assert main(argv) == 2

    assert printed in capsys.readouterr().err


@pytest.mark.parametrize("argv", [["--days", "5"], ["--apply", "--days", "0"], ["--apply", "--check"]])
def test_usage_errors_exit_2(argv):
    with pytest.raises(SystemExit) as raised:
        main(argv)
    assert raised.value.code == 2
