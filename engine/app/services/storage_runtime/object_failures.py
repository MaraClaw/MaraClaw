"""Storage failures that spoil one object and say nothing about the bucket, the credentials or the host.

A caller that settles objects one by one (the workspace mirror) may carry on past exactly these. Everything else a
provider or the accounting ledger answers (denied access, bad credentials, throttling, 5xx, transport, accounting
trouble) stays unclassified here and keeps stopping the caller.
"""

from enum import StrEnum
from typing import Final

from botocore.exceptions import ClientError

from app.services.storage_runtime.base import StorageConditionalRaceError, StorageDeleteFailedError
from app.services.storage_runtime.quota_errors import ManagedKeyError
from app.services.storage_runtime.s3_types import client_error_operation, client_error_response

# Provider codes that name one object, not the bucket: an archived object cannot be read until it is restored.
_OBJECT_CODES: Final = frozenset({"InvalidObjectState"})


class StorageObjectRefusedError(ClientError):
    """The provider refuses this one object for a reason a retry does not change, such as an archived object.

    It is still the ``ClientError`` the provider raised, so a caller that handles provider errors keeps doing so.
    """

    def __init__(self, cause: ClientError) -> None:
        super().__init__(client_error_response(cause), client_error_operation(cause))


def refused_object(exc: ClientError) -> StorageObjectRefusedError | None:
    """``exc`` as a per-object refusal when the provider answered with a code that names one object, else None."""
    response = client_error_response(exc)
    status = response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    if status is not None and (status == 429 or status >= 500):
        return None
    code = response.get("Error", {}).get("Code", "")
    return StorageObjectRefusedError(exc) if code in _OBJECT_CODES else None


class ObjectFailure(StrEnum):
    TRANSIENT = "transient"
    PERMANENT = "permanent"


PER_OBJECT_ERRORS: Final = (
    StorageObjectRefusedError,
    ManagedKeyError,
    StorageConditionalRaceError,
    StorageDeleteFailedError,
)


def object_failure(exc: BaseException) -> ObjectFailure | None:
    """How a failure of one object lasts, or None when it may be about more than that object.

    A key the provider will not serve or that is no managed key keeps failing until something changes; a conditional
    write that kept racing is worth another try next time. A failed delete is per-object only while every code the
    provider named is object-specific (none at all, or one of ``_OBJECT_CODES``) and is retried, never recorded as
    refused: a code such as ``AccessDenied``, ``SlowDown`` or ``InternalError``, alone or mixed in, may hold for every key.
    """
    match exc:
        case StorageObjectRefusedError() | ManagedKeyError():
            return ObjectFailure.PERMANENT
        case StorageConditionalRaceError():
            return ObjectFailure.TRANSIENT
        case StorageDeleteFailedError() if exc.codes <= _OBJECT_CODES:
            return ObjectFailure.TRANSIENT
        case _:
            return None
