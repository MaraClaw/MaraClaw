"""GCSClient mutations and signing under the S3 client protocol, driven through a fake transport."""

from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import NamedTuple, override

import httpx
import pytest
from botocore.exceptions import ClientError, ConnectTimeoutError, EndpointConnectionError

from app.services.storage_runtime.gcs_auth import GCSAuth
from app.services.storage_runtime.gcs_client import GCSClient
from app.services.storage_runtime.gcs_transport import GCSTransport, object_path
from app.services.storage_runtime.s3_connection import S3Client, S3CopyArguments, S3ObjectIdentity
from app.services.storage_runtime.upload_source import UploadSource, open_upload_source

BUCKET = "bkt"
GEN = "1765694759123456"
OTHER = "1765694759999999"
SIGNED = "https://storage.googleapis.com/bkt/k?X-Goog-Signature=abc"
UPLOAD_PATH = f"/upload/storage/v1/b/{BUCKET}/o"
REWRITE_PATH = "/storage/v1/b/srcbkt/o/src%2Fa%20b.txt/rewriteTo/b/bkt/o/dst%2Fb.txt"
MEDIA = {"uploadType": "media", "name": "k"}
CHUNK_LIMIT = 1024 * 1024

type Reply = httpx.Response | Exception


class Call(NamedTuple):
    method: str
    path: str
    params: dict[str, str]
    headers: dict[str, str]
    stream: bool
    retry: bool


class FakeAuth(GCSAuth):
    """Records what it was asked to sign and answers with a scripted URL."""

    def __init__(self, url: str | None) -> None:
        self.url: str | None = url
        self.signed: list[tuple[str, str, str | None, int]] = []

    @override
    def sign(self, *, bucket: str, key: str, disposition: str | None, expires: int) -> str | None:
        self.signed.append((bucket, key, disposition, expires))
        return self.url


class FakeTransport(GCSTransport):
    """Answers each request with the next scripted reply and drains the request body the way a real send would."""

    def __init__(self, *replies: Reply) -> None:
        self.signer: FakeAuth = FakeAuth(SIGNED)
        self.auth = self.signer
        self.replies: list[Reply] = list(replies)
        self.calls: list[Call] = []
        self.bodies: list[bytes] = []
        self.chunk_sizes: list[list[int]] = []
        self.before_send: Callable[[], None] = lambda: None

    @override
    def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        content: bytes | Iterable[bytes] = b"",
        stream: bool = False,
        retry: bool = False,
    ) -> httpx.Response:
        self.before_send()
        self.calls.append(Call(method, path, dict(params or {}), dict(headers or {}), stream, retry))
        parts = [content] if isinstance(content, bytes) else list(content)
        self.bodies.append(b"".join(parts))
        self.chunk_sizes.append([len(part) for part in parts])
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def _client(*replies: Reply) -> tuple[GCSClient, FakeTransport]:
    transport = FakeTransport(*replies)
    return GCSClient(transport), transport


def as_s3(client: GCSClient) -> S3Client:
    """The client where the backend uses it: proves the mutation signatures satisfy the S3 protocol."""
    return client


def _json(payload: object) -> httpx.Response:
    return httpx.Response(200, json=payload)


def _object(generation: object = GEN) -> httpx.Response:
    return _json({"kind": "storage#object", "name": "k", "generation": generation, "size": "5"})


def _refused(status: int) -> ClientError:
    return ClientError({"Error": {"Code": str(status)}, "ResponseMetadata": {"HTTPStatusCode": status}}, "Op")


def _source(tmp_path: Path, data: bytes) -> UploadSource:
    path = tmp_path / "payload.bin"
    _ = path.write_bytes(data)
    return open_upload_source(path, with_md5=False)


def _rewrite(done: bool, token: object = None, generation: str = OTHER) -> httpx.Response:
    payload: dict[str, object] = {"kind": "storage#rewriteResponse", "done": done}
    if token is not None:
        payload["rewriteToken"] = token
    if done:
        payload["resource"] = {"generation": generation}
    return _json(payload)


# -- put_object -----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("body", [b"hello", b""])
def test_put_sends_one_simple_media_upload_with_an_explicit_type_and_known_length(body: bytes) -> None:
    client, transport = _client(_object())

    response = as_s3(client).put_object(Bucket=BUCKET, Key="dir/a b.txt", Body=body, ContentType="text/plain")

    params = {"uploadType": "media", "name": "dir/a b.txt"}
    headers = {"Content-Type": "text/plain", "Content-Length": str(len(body))}
    assert transport.calls == [Call("POST", UPLOAD_PATH, params, headers, False, False)]
    assert transport.bodies == [body]
    assert response == {"ETag": GEN}


def test_put_if_none_match_becomes_a_zero_generation_precondition() -> None:
    client, transport = _client(_object())

    _ = as_s3(client).put_object(Bucket=BUCKET, Key="k", Body=b"x", ContentType="text/plain", IfNoneMatch="*")

    assert transport.calls[0].params == MEDIA | {"ifGenerationMatch": "0"}


def test_put_refuses_any_other_if_none_match_before_sending() -> None:
    client, transport = _client(_object())

    with pytest.raises(ValueError, match="IfNoneMatch"):
        _ = as_s3(client).put_object(Bucket=BUCKET, Key="k", Body=b"x", ContentType="text/plain", IfNoneMatch=GEN)

    assert transport.calls == []


def test_put_streams_a_sized_body_in_bounded_chunks_without_reading_ahead(tmp_path: Path) -> None:
    data = b"0123456789abcdef" * (2 * 65536 + 1) + b"tail"
    with _source(tmp_path, data) as source:
        client, transport = _client(_object())
        positions: list[int] = []
        transport.before_send = lambda: positions.append(source.stream.tell())

        _ = as_s3(client).put_object(
            Bucket=BUCKET, Key="k", Body=source.body(), ContentLength=source.size, ContentType="text/plain"
        )

    assert positions == [0]
    assert transport.calls[0].headers == {"Content-Type": "text/plain", "Content-Length": str(len(data))}
    assert transport.bodies == [data]
    (sizes,) = transport.chunk_sizes
    assert len(sizes) > 1
    assert max(sizes) <= CHUNK_LIMIT


def test_put_refuses_a_streamed_body_without_its_length(tmp_path: Path) -> None:
    with _source(tmp_path, b"abc") as source:
        client, transport = _client(_object())

        with pytest.raises(ValueError, match="ContentLength"):
            _ = as_s3(client).put_object(Bucket=BUCKET, Key="k", Body=source.body(), ContentType="text/plain")

    assert transport.calls == []


def test_put_fails_when_the_source_ends_before_its_declared_length(tmp_path: Path) -> None:
    path = tmp_path / "shrinking.bin"
    _ = path.write_bytes(b"0123456789")
    with open_upload_source(path, with_md5=False) as source:
        _ = path.write_bytes(b"0123")
        client, _ = _client(_object())

        with pytest.raises(OSError, match="ended"):
            _ = as_s3(client).put_object(
                Bucket=BUCKET, Key="k", Body=source.body(), ContentLength=source.size, ContentType="text/plain"
            )


@pytest.mark.parametrize(
    "failure", [_refused(412), _refused(503), OSError("reset"), EndpointConnectionError(endpoint_url="x")]
)
def test_put_raises_the_transports_failure_unchanged_after_one_send(failure: Exception) -> None:
    client, transport = _client(failure, _object())

    with pytest.raises(type(failure)) as raised:
        _ = as_s3(client).put_object(Bucket=BUCKET, Key="k", Body=b"x", ContentType="text/plain", IfNoneMatch="*")

    assert raised.value is failure
    assert len(transport.calls) == 1


@pytest.mark.parametrize(
    "reply",
    [
        _json(["list"]),
        _json({}),
        _json({"generation": 5}),
        _json({"generation": "0"}),
        _json({"generation": "abc"}),
        httpx.Response(200, content=b"<html>"),
    ],
)
def test_put_rejects_a_success_that_does_not_name_a_generation(reply: httpx.Response) -> None:
    client, _ = _client(reply)

    with pytest.raises(OSError):
        _ = as_s3(client).put_object(Bucket=BUCKET, Key="k", Body=b"x", ContentType="text/plain")


# -- put_generation -------------------------------------------------------------------------------------------------


def test_put_generation_overwrites_only_the_named_generation() -> None:
    client, transport = _client(_object(OTHER))

    response = client.put_generation(GEN, Bucket=BUCKET, Key="k", Body=b"new", ContentType="text/plain")

    assert transport.calls[0].params == MEDIA | {"ifGenerationMatch": GEN}
    assert transport.calls[0].headers == {"Content-Type": "text/plain", "Content-Length": "3"}
    assert response == {"ETag": OTHER}


@pytest.mark.parametrize("status", [404, 412])
def test_put_generation_raises_the_providers_refusal(status: int) -> None:
    refusal = _refused(status)
    client, transport = _client(refusal, _object())

    with pytest.raises(ClientError) as raised:
        _ = client.put_generation(GEN, Bucket=BUCKET, Key="k", Body=b"new", ContentType="text/plain")

    assert raised.value is refusal
    assert len(transport.calls) == 1


@pytest.mark.parametrize("value", ["", "0", f'"{GEN}"', "abc", "-1"])
def test_put_generation_refuses_a_malformed_generation_before_sending(value: str) -> None:
    client, transport = _client(_object())

    with pytest.raises(OSError, match="generation"):
        _ = client.put_generation(value, Bucket=BUCKET, Key="k", Body=b"new", ContentType="text/plain")

    assert transport.calls == []


def test_put_generation_refuses_a_second_condition_before_sending() -> None:
    client, transport = _client(_object())

    with pytest.raises(ValueError, match="IfNoneMatch"):
        _ = client.put_generation(GEN, Bucket=BUCKET, Key="k", Body=b"n", ContentType="text/plain", IfNoneMatch="*")

    assert transport.calls == []


# -- delete_object and delete_generation ----------------------------------------------------------------------------


def test_delete_object_is_one_unconditional_delete_that_is_never_retried() -> None:
    client, transport = _client(httpx.Response(204))

    result = as_s3(client).delete_object(Bucket=BUCKET, Key="dir/a b.txt")

    assert transport.calls == [Call("DELETE", object_path(BUCKET, "dir/a b.txt"), {}, {}, False, False)]
    assert result is None


def test_delete_object_treats_a_missing_key_as_deleted() -> None:
    client, transport = _client(_refused(404))

    assert as_s3(client).delete_object(Bucket=BUCKET, Key="gone") is None
    assert len(transport.calls) == 1


@pytest.mark.parametrize(
    "failure", [_refused(403), _refused(503), OSError("reset"), EndpointConnectionError(endpoint_url="x")]
)
def test_delete_object_raises_every_other_failure_unchanged(failure: Exception) -> None:
    client, _ = _client(failure)

    with pytest.raises(type(failure)) as raised:
        _ = as_s3(client).delete_object(Bucket=BUCKET, Key="k")

    assert raised.value is failure


def test_delete_generation_deletes_only_the_named_generation() -> None:
    client, transport = _client(httpx.Response(204))

    result = client.delete_generation(BUCKET, "dir/a b.txt", GEN)

    assert transport.calls == [
        Call("DELETE", object_path(BUCKET, "dir/a b.txt"), {"ifGenerationMatch": GEN}, {}, False, False)
    ]
    assert result is None


@pytest.mark.parametrize("status", [404, 412])
def test_delete_generation_raises_the_providers_refusal(status: int) -> None:
    refusal = _refused(status)
    client, _ = _client(refusal)

    with pytest.raises(ClientError) as raised:
        client.delete_generation(BUCKET, "k", GEN)

    assert raised.value is refusal


@pytest.mark.parametrize("value", ["", "0", f'"{GEN}"', "abc"])
def test_delete_generation_refuses_a_malformed_generation_before_sending(value: str) -> None:
    client, transport = _client(httpx.Response(204))

    with pytest.raises(OSError, match="generation"):
        client.delete_generation(BUCKET, "k", value)

    assert transport.calls == []


# -- copy_object ----------------------------------------------------------------------------------------------------


def _copy(client: GCSClient, etag: str = f'"{GEN}"') -> Mapping[str, object]:
    return as_s3(client).copy_object(
        Bucket=BUCKET,
        Key="dst/b.txt",
        CopySource={"Bucket": "srcbkt", "Key": "src/a b.txt"},
        CopySourceIfMatch=etag,
    )


@pytest.mark.parametrize("etag", [f'"{GEN}"', GEN])
def test_copy_rewrites_server_side_from_the_listed_generation_only(etag: str) -> None:
    client, transport = _client(_rewrite(done=True))

    response = _copy(client, etag)

    assert transport.calls == [Call("POST", REWRITE_PATH, {"ifSourceGenerationMatch": GEN}, {}, False, False)]
    assert transport.bodies == [b""]
    assert response == {"CopyObjectResult": {"ETag": OTHER}}


def test_copy_follows_the_rewrite_token_until_the_provider_is_done() -> None:
    client, transport = _client(_rewrite(done=False, token="t1"), _rewrite(done=False, token="t2"), _rewrite(done=True))

    response = _copy(client)

    pinned = {"ifSourceGenerationMatch": GEN}
    assert [call.params for call in transport.calls] == [
        pinned,
        pinned | {"rewriteToken": "t1"},
        pinned | {"rewriteToken": "t2"},
    ]
    assert {call.path for call in transport.calls} == {REWRITE_PATH}
    assert response == {"CopyObjectResult": {"ETag": OTHER}}


def _copy_over(
    client: GCSClient, *, if_match: str | None = None, if_none_match: str | None = None
) -> Mapping[str, object]:
    arguments: S3CopyArguments = {
        "Bucket": BUCKET,
        "Key": "dst/b.txt",
        "CopySource": {"Bucket": "srcbkt", "Key": "src/a b.txt"},
        "CopySourceIfMatch": f'"{GEN}"',
    }
    if if_match is not None:
        arguments["IfMatch"] = if_match
    if if_none_match is not None:
        arguments["IfNoneMatch"] = if_none_match
    return as_s3(client).copy_object(**arguments)


@pytest.mark.parametrize(
    ("if_match", "if_none_match", "pinned"),
    [(None, "*", "0"), (f'"{OTHER}"', None, OTHER)],
    ids=["absence-is-generation-zero", "version"],
)
def test_copy_pins_the_destination_generation_on_every_rewrite_round(
    if_match: str | None, if_none_match: str | None, pinned: str
) -> None:
    client, transport = _client(_rewrite(done=False, token="t1"), _rewrite(done=False, token="t2"), _rewrite(done=True))

    response = _copy_over(client, if_match=if_match, if_none_match=if_none_match)

    both = {"ifSourceGenerationMatch": GEN, "ifGenerationMatch": pinned}
    assert [call.params for call in transport.calls] == [
        both,
        both | {"rewriteToken": "t1"},
        both | {"rewriteToken": "t2"},
    ]
    assert response == {"CopyObjectResult": {"ETag": OTHER}}


@pytest.mark.parametrize(
    ("if_match", "if_none_match", "error"),
    [
        (f'"{OTHER}"', "*", ValueError),
        (None, f'"{OTHER}"', ValueError),
        ("", None, OSError),
        ('"0"', None, OSError),
        ("abc", None, OSError),
    ],
    ids=["both-conditions", "none-match-that-is-not-a-star", "empty", "zero", "not-a-generation"],
)
def test_copy_refuses_a_destination_condition_it_cannot_pin_before_sending(
    if_match: str | None, if_none_match: str | None, error: type[Exception]
) -> None:
    client, transport = _client(_rewrite(done=True))

    with pytest.raises(error):
        _ = _copy_over(client, if_match=if_match, if_none_match=if_none_match)

    assert transport.calls == []


@pytest.mark.parametrize(
    "replies",
    [
        [_rewrite(done=False)],
        [_rewrite(done=False, token="")],
        [_rewrite(done=False, token=5)],
        [_rewrite(done=False, token="t1"), _rewrite(done=False, token="t1")],
    ],
)
def test_copy_rejects_a_rewrite_that_cannot_make_progress(replies: list[httpx.Response]) -> None:
    client, _ = _client(*replies)

    with pytest.raises(OSError, match="rewrite"):
        _ = _copy(client)


def test_copy_gives_up_after_a_bounded_number_of_rewrite_rounds() -> None:
    client, transport = _client(*(_rewrite(done=False, token=f"t{round_}") for round_ in range(5000)))

    with pytest.raises(OSError, match="rewrite"):
        _ = _copy(client)

    assert len(transport.calls) < 5000


@pytest.mark.parametrize(
    "reply",
    [
        _json({"done": True}),
        _json({"done": True, "resource": {"generation": "0"}}),
        _json({"done": True, "resource": []}),
        _json({"done": "yes", "resource": {"generation": OTHER}}),
        _json({"resource": {"generation": OTHER}}),
        _json(["list"]),
        httpx.Response(200, content=b"<html>"),
    ],
)
def test_copy_rejects_a_rewrite_answer_that_does_not_name_the_new_generation(reply: httpx.Response) -> None:
    client, _ = _client(reply)

    with pytest.raises(OSError):
        _ = _copy(client)


@pytest.mark.parametrize("status", [404, 412])
def test_copy_raises_the_providers_refusal_for_the_caller_to_classify(status: int) -> None:
    refusal = _refused(status)
    client, _ = _client(refusal)

    with pytest.raises(ClientError) as raised:
        _ = _copy(client)

    assert raised.value is refusal


def test_copy_does_not_retry_a_round_that_fails_midway() -> None:
    failure = _refused(503)
    client, transport = _client(_rewrite(done=False, token="t1"), failure, _rewrite(done=True))

    with pytest.raises(ClientError) as raised:
        _ = _copy(client)

    assert raised.value is failure
    assert len(transport.calls) == 2


@pytest.mark.parametrize("etag", ['"abc"', '""', '"0"'])
def test_copy_refuses_a_malformed_source_etag_before_sending(etag: str) -> None:
    client, transport = _client(_rewrite(done=True))

    with pytest.raises(OSError, match="generation"):
        _ = _copy(client, etag)

    assert transport.calls == []


# -- delete_objects -------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("etag", "reply", "verdict"),
    [
        (None, httpx.Response(204), None),
        (GEN, httpx.Response(204), None),
        (None, _refused(404), None),
        (GEN, _refused(404), "NoSuchKey"),
        (GEN, _refused(412), "PreconditionFailed"),
        (None, _refused(401), "AccessDenied"),
        (None, _refused(403), "AccessDenied"),
        (None, _refused(400), "InvalidRequest"),
        (None, _refused(409), "InvalidRequest"),
        (None, _refused(500), "InternalError"),
        (None, _refused(503), "InternalError"),
        (None, _refused(302), "InternalError"),
        (None, OSError("reset"), "InternalError"),
        (None, EndpointConnectionError(endpoint_url="x"), "InvalidRequest"),
        (None, ConnectTimeoutError(endpoint_url="x"), "InvalidRequest"),
        (None, ValueError("path"), "InvalidRequest"),
    ],
)
def test_delete_objects_maps_each_answer_to_the_s3_verdict_the_batch_code_reads(
    etag: str | None, reply: Reply, verdict: str | None
) -> None:
    client, transport = _client(reply)
    objects: list[S3ObjectIdentity] = [{"Key": "k"}] if etag is None else [{"Key": "k", "ETag": f'"{etag}"'}]

    response = as_s3(client).delete_objects(Bucket=BUCKET, Delete={"Objects": objects})

    errors = [] if verdict is None else [{"Key": "k", "Code": verdict}]
    assert response == {"Deleted": [] if verdict is not None else [{"Key": "k"}], "Errors": errors}
    params = {} if etag is None else {"ifGenerationMatch": etag}
    assert transport.calls == [Call("DELETE", object_path(BUCKET, "k"), params, {}, False, False)]


def test_delete_objects_never_loses_a_verdict_to_a_later_failure() -> None:
    client, transport = _client(httpx.Response(204), OSError("reset"), httpx.Response(204))
    objects: list[S3ObjectIdentity] = [{"Key": "a"}, {"Key": "b"}, {"Key": "c"}]

    response = as_s3(client).delete_objects(Bucket=BUCKET, Delete={"Objects": objects})

    assert response == {
        "Deleted": [{"Key": "a"}, {"Key": "c"}],
        "Errors": [{"Key": "b", "Code": "InternalError"}],
    }
    assert [call.path for call in transport.calls] == [object_path(BUCKET, key) for key in "abc"]


def test_delete_objects_refuses_a_malformed_etag_without_sending_it() -> None:
    client, transport = _client(httpx.Response(204))
    objects: list[S3ObjectIdentity] = [{"Key": "a", "ETag": '"abc"'}, {"Key": "b", "ETag": '""'}, {"Key": "c"}]

    response = as_s3(client).delete_objects(Bucket=BUCKET, Delete={"Objects": objects})

    assert response == {
        "Deleted": [{"Key": "c"}],
        "Errors": [{"Key": "a", "Code": "InvalidRequest"}, {"Key": "b", "Code": "InvalidRequest"}],
    }
    assert [call.path for call in transport.calls] == [object_path(BUCKET, "c")]


# -- generate_presigned_url -----------------------------------------------------------------------------------------


def test_presign_signs_the_object_with_its_disposition_and_lifetime() -> None:
    client, transport = _client()
    disposition = 'attachment; filename="r.txt"'

    url = as_s3(client).generate_presigned_url(
        ClientMethod="get_object",
        Params={"Bucket": BUCKET, "Key": "a b.txt", "ResponseContentDisposition": disposition},
        ExpiresIn=60,
    )

    assert url == SIGNED
    assert transport.signer.signed == [(BUCKET, "a b.txt", disposition, 60)]
    assert transport.calls == []


def test_presign_without_a_filename_signs_no_disposition() -> None:
    client, transport = _client()

    _ = as_s3(client).generate_presigned_url(
        ClientMethod="get_object", Params={"Bucket": BUCKET, "Key": "k"}, ExpiresIn=3600
    )

    assert transport.signer.signed == [(BUCKET, "k", None, 3600)]


def test_presign_is_empty_when_the_credentials_cannot_sign() -> None:
    client, transport = _client()
    transport.signer.url = None

    url = as_s3(client).generate_presigned_url(
        ClientMethod="get_object", Params={"Bucket": BUCKET, "Key": "k"}, ExpiresIn=60
    )

    assert url == ""


def test_presign_refuses_every_method_but_get_object() -> None:
    client, transport = _client()

    with pytest.raises(ValueError, match="get_object"):
        _ = as_s3(client).generate_presigned_url(
            ClientMethod="put_object", Params={"Bucket": BUCKET, "Key": "k"}, ExpiresIn=60
        )

    assert transport.signer.signed == []
