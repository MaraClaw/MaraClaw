"""Native GCS writes under the `S3Client` protocol: upload, delete, server-side copy and signed URLs.

The generation is the ETag of every answer and no VersionId is ever reported, matching `GCSReads`. Every call is sent
once: a mutation is never retried, and a failure leaves this module as the transport raised it, so the quota ledger
classifies it like an S3 one. Only `delete_objects` answers per key instead of raising, because a batch that already
deleted keys must not lose their verdicts. All calls block; the caller runs them on its thread lane.
"""

from collections.abc import Iterator, Mapping
from typing import Final, Unpack
from urllib.parse import quote

import httpx
from botocore.exceptions import ClientError, ConnectTimeoutError, EndpointConnectionError

from app.core.json_types import is_str_dict, json_value_from_response
from app.services.storage_runtime.gcs_reads import GCSReads
from app.services.storage_runtime.gcs_transport import generation, object_path
from app.services.storage_runtime.s3_connection import (
    S3CopyArguments,
    S3DeleteArguments,
    S3ObjectArguments,
    S3ObjectIdentity,
    S3PresignArguments,
    S3PutArguments,
)
from app.services.storage_runtime.s3_types import client_error_response
from app.services.storage_runtime.upload_source import SizedBody

_CHUNK_BYTES: Final = 1024 * 1024
# A rewrite that copies in place finishes in one round; a cross-location one takes a round per provider-sized slice.
_MAX_REWRITE_ROUNDS: Final = 1024


def _malformed(what: str) -> OSError:
    return OSError(f"GCS returned {what}")


def _json_object(response: httpx.Response) -> dict[str, object]:
    try:
        payload = json_value_from_response(response)
    except ValueError:
        raise _malformed("a body that is not JSON") from None
    if not is_str_dict(payload):
        raise _malformed("a body that is not a JSON object")
    return payload


def _resource_generation(resource: object) -> str:
    return generation(resource.get("generation") if is_str_dict(resource) else None)


def _chunks(body: SizedBody, size: int) -> Iterator[bytes]:
    """The first `size` bytes of `body`, a bounded chunk at a time and only as the transport pulls them."""
    remaining = size
    while remaining:
        chunk = body.read(min(_CHUNK_BYTES, remaining))
        if not chunk:
            raise OSError("The upload source ended before its declared length")
        remaining -= len(chunk)
        yield chunk


def _status(failure: ClientError) -> int | None:
    return client_error_response(failure).get("ResponseMetadata", {}).get("HTTPStatusCode")


def _refusal_code(status: int | None, *, conditional: bool) -> str | None:
    """The S3 code of a refused delete; `None` when a key that was not asked for by generation is already gone."""
    match status:
        case 404 if not conditional:
            return None
        case 404:
            return "NoSuchKey"
        case 412:
            return "PreconditionFailed"
        case 401 | 403:
            return "AccessDenied"
        case int() if 400 <= status < 500:
            return "InvalidRequest"
        case _:
            return "InternalError"


def _destination_pin(copy: S3CopyArguments) -> dict[str, str]:
    """The `ifGenerationMatch` a copy's destination condition stands for: `IfNoneMatch="*"` is absence, generation 0."""
    match copy.get("IfMatch"), copy.get("IfNoneMatch"):
        case None, None:
            return {}
        case None, "*":
            return {"ifGenerationMatch": "0"}
        case str() as etag, None:
            return {"ifGenerationMatch": generation(etag.strip('"'))}
        case _:
            raise ValueError("A copy pins its destination to one generation or to absence, never both or another match")


class GCSClient(GCSReads):
    """The write half of the `S3Client` protocol on the native GCS API, plus the generation-conditional calls."""

    def put_object(self, **kwargs: Unpack[S3PutArguments]) -> Mapping[str, object]:
        """One simple media upload; `IfNoneMatch="*"` becomes `ifGenerationMatch=0`, so an occupied key is a 412."""
        match kwargs.get("IfNoneMatch"):
            case None:
                return self._upload(kwargs, None)
            case "*":
                return self._upload(kwargs, "0")
            case _:
                raise ValueError("Only IfNoneMatch=* maps to a GCS precondition")

    def put_generation(self, generation_match: str, **kwargs: Unpack[S3PutArguments]) -> Mapping[str, object]:
        """An upload that replaces the object only while it still has `generation_match`; 404 and 412 raise."""
        if "IfNoneMatch" in kwargs:
            raise ValueError("IfNoneMatch cannot combine with a generation match")
        return self._upload(kwargs, generation(generation_match))

    def _upload(self, put: S3PutArguments, match: str | None) -> Mapping[str, object]:
        """Send the body with a known length: bytes as they are, a sized body as a lazily read bounded stream."""
        body = put["Body"]
        if isinstance(body, bytes):
            size, content = len(body), body
        else:
            length = put.get("ContentLength")
            if length is None:
                raise ValueError("A streamed upload needs its ContentLength")
            size, content = length, _chunks(body, length)
        params = {"uploadType": "media", "name": put["Key"]}
        if match is not None:
            params["ifGenerationMatch"] = match
        response = self.transport.request(
            "POST",
            f"/upload/storage/v1/b/{quote(put['Bucket'], safe='')}/o",
            params=params,
            headers={"Content-Type": put["ContentType"], "Content-Length": str(size)},
            content=content,
        )
        return {"ETag": _resource_generation(_json_object(response))}

    def delete_object(self, **kwargs: Unpack[S3ObjectArguments]) -> None:
        """One unconditional DELETE; a key that is already gone counts as deleted."""
        try:
            _ = self.transport.request("DELETE", object_path(kwargs["Bucket"], kwargs["Key"]))
        except ClientError as failure:
            if _status(failure) != 404:
                raise

    def delete_generation(self, bucket: str, key: str, generation_match: str) -> None:
        """A DELETE that removes the object only while it still has `generation_match`; 404 and 412 raise."""
        params = {"ifGenerationMatch": generation(generation_match)}
        _ = self.transport.request("DELETE", object_path(bucket, key), params=params)

    def delete_objects(self, **kwargs: Unpack[S3DeleteArguments]) -> Mapping[str, object]:
        """One DELETE per key, in order, each answered with its own verdict and never repeated.

        A key listed with an ETag is deleted only while it has that generation. A failure of one key never discards
        the verdicts of the others: a refusal that left the key alone is a definite code, anything that may have
        reached the server is `InternalError`, which the batch settles as unconfirmed.
        """
        deleted: list[dict[str, str]] = []
        errors: list[dict[str, str]] = []
        for item in kwargs["Delete"].get("Objects", []):
            code = self._delete_verdict(kwargs["Bucket"], item)
            if code is None:
                deleted.append({"Key": item["Key"]})
            else:
                errors.append({"Key": item["Key"], "Code": code})
        return {"Deleted": deleted, "Errors": errors}

    def _delete_verdict(self, bucket: str, item: S3ObjectIdentity) -> str | None:
        etag = item.get("ETag")
        try:
            params = {} if etag is None else {"ifGenerationMatch": generation(etag.strip('"'))}
        except OSError:
            return "InvalidRequest"
        try:
            _ = self.transport.request("DELETE", object_path(bucket, item["Key"]), params=params)
        except ClientError as failure:
            return _refusal_code(_status(failure), conditional=etag is not None)
        except EndpointConnectionError, ConnectTimeoutError, ValueError:
            return "InvalidRequest"
        except OSError:
            return "InternalError"
        return None

    def copy_object(self, **kwargs: Unpack[S3CopyArguments]) -> Mapping[str, object]:
        """A server-side rewrite of the source generation the caller listed, followed by token until it is done.

        The source is pinned by `ifSourceGenerationMatch` and never selected by an older generation, so a changed source
        is a 412 and a missing one a 404. A destination condition is pinned by `ifGenerationMatch` the same way, so a
        destination another writer created, edited or removed is a 412 or a 404 as well. Both pins ride every round,
        the continuation token only resumes the slice, and both are checked before the first request. A refusal is
        a definite answer; a failure of any other kind leaves the rewrite's outcome unknown. A rewrite that names no
        continuation, repeats a token or never finishes is an error, never a loop.
        """
        source = kwargs["CopySource"]
        params = {"ifSourceGenerationMatch": generation(kwargs["CopySourceIfMatch"].strip('"'))} | _destination_pin(
            kwargs
        )
        path = (
            f"{object_path(source['Bucket'], source['Key'])}"
            f"/rewriteTo/b/{quote(kwargs['Bucket'], safe='')}/o/{quote(kwargs['Key'], safe='')}"
        )
        seen: set[str] = set()
        for _ in range(_MAX_REWRITE_ROUNDS):
            payload = _json_object(self.transport.request("POST", path, params=params))
            match payload.get("done"):
                case True:
                    return {"CopyObjectResult": {"ETag": _resource_generation(payload.get("resource"))}}
                case False:
                    token = payload.get("rewriteToken")
                    if not isinstance(token, str) or not token or token in seen:
                        raise _malformed("a rewrite that cannot continue")
                    seen.add(token)
                    params = params | {"rewriteToken": token}
                case _:
                    raise _malformed("a rewrite without a done flag")
        raise _malformed("a rewrite that does not finish")

    def generate_presigned_url(self, **kwargs: Unpack[S3PresignArguments]) -> str:
        """A V4 URL for a GET of the object, or `""` when the credentials cannot sign and the caller must relay the bytes."""
        if kwargs["ClientMethod"] != "get_object":
            raise ValueError("Only get_object can be presigned")
        params = kwargs["Params"]
        signed = self.transport.auth.sign(
            bucket=params["Bucket"],
            key=params["Key"],
            disposition=params.get("ResponseContentDisposition"),
            expires=kwargs["ExpiresIn"],
        )
        return signed or ""
