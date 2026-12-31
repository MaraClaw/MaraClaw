from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from math import isfinite
from typing import Final, override

import httpx

from app.core.json_types import JsonObject, json_object_from, json_object_from_response
from app.records.outbound_plan import OutboundProvider


@dataclass
class ProviderDeliveryError(RuntimeError):
    provider: OutboundProvider
    code: str
    retry_at: datetime | None = None

    @override
    def __str__(self) -> str:
        return f"{self.provider}: {self.code}"


class ProviderPayloadRejectedError(ProviderDeliveryError):
    pass


class ProviderPermanentError(ProviderDeliveryError):
    """The provider says the destination is gone; no later attempt can succeed."""


_PERMANENT_CODES: Final = {OutboundProvider.SLACK: frozenset({"channel_not_found", "is_archived"})}
_DISCORD_UNKNOWN_CHANNEL: Final = 10003


def delivery_error(provider: OutboundProvider, code: str, retry_at: datetime | None = None) -> ProviderDeliveryError:
    error_type = (
        ProviderPermanentError if code in _PERMANENT_CODES.get(provider, frozenset()) else ProviderDeliveryError
    )
    return error_type(provider, code, retry_at)


def provider_deadline(response: httpx.Response, now: datetime) -> datetime | None:
    deadlines: list[datetime] = []
    header = response.headers["Retry-After"].strip() if "Retry-After" in response.headers else ""
    if header:
        try:
            seconds = float(header)
        except ValueError:
            try:
                date = parsedate_to_datetime(header)
            except ValueError, TypeError, OverflowError:
                pass
            else:
                deadlines.append(date.replace(tzinfo=UTC) if date.tzinfo is None else date)
        else:
            if isfinite(seconds) and 0 <= seconds <= timedelta.max.total_seconds():
                with suppress(OverflowError):
                    deadlines.append(now + timedelta(seconds=seconds))
    if response.request.url.host == "discord.com" and response.status_code == 429:
        try:
            body = json_object_from_response(response)
        except ValueError:
            body = {}
        delay = body.get("retry_after")
        if isinstance(delay, (int, float)) and not isinstance(delay, bool):
            with suppress(OverflowError):
                if isfinite(delay) and delay >= 0:
                    deadlines.append(now + timedelta(seconds=delay))
    return max(deadlines) if deadlines else None


def raise_for_status_without_url(response: httpx.Response, answered_by: str) -> None:
    """``response.raise_for_status()`` for a URL that holds a secret: the error's text never names the URL, as httpx's does."""
    if not response.is_success:
        message = f"{answered_by} answered HTTP {response.status_code}"
        raise httpx.HTTPStatusError(message, request=response.request, response=response)


def response_body(response: httpx.Response, provider: OutboundProvider) -> JsonObject:
    if response.status_code >= 400:
        if provider == OutboundProvider.DISCORD and response.status_code == 400:
            body = json_object_from_response(response)
            if body.get("code") == 50035 and bool(json_object_from(body.get("errors")).get("content")):
                raise ProviderPayloadRejectedError(provider, "invalid_content")
        if provider == OutboundProvider.DISCORD and response.status_code == 404:
            with suppress(ValueError):
                if json_object_from_response(response).get("code") == _DISCORD_UNKNOWN_CHANNEL:
                    raise ProviderPermanentError(provider, "unknown_channel")
        raise_for_status_without_url(response, provider)
    body = json_object_from_response(response)
    if provider == OutboundProvider.SLACK and body.get("error") in {"msg_too_long", "no_text"}:
        raise ProviderPayloadRejectedError(provider, str(body["error"]))
    return body


def retry_at(error: Exception, now: datetime) -> datetime | None:
    if isinstance(error, ProviderDeliveryError):
        return error.retry_at
    if isinstance(error, httpx.HTTPStatusError):
        return provider_deadline(error.response, now)
    return None
