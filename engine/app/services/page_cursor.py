"""Opaque keyset positions. Callers authorize the view before decoding its cursor."""

import hmac
from base64 import b64decode, urlsafe_b64encode

from cryptography.fernet import Fernet, InvalidToken
from fastapi import HTTPException
from pydantic import BaseModel

from app.config import get_settings


def _cipher(scope: str) -> Fernet:
    """Bind the position to a versioned resource and its effective filters."""
    key = hmac.digest(get_settings().SECRET_KEY.encode(), f"page-v1:{scope}".encode(), "sha256")
    return Fernet(urlsafe_b64encode(key))


def encode_cursor(scope: str, position: BaseModel) -> str:
    return _cipher(scope).encrypt(position.model_dump_json().encode()).decode()


def decode_cursor[T: BaseModel](raw: str | None, scope: str, model: type[T]) -> T | None:
    if raw is None:
        return None
    try:
        # Fernet's decoder alone accepts trailing characters and noncanonical padding.
        if urlsafe_b64encode(b64decode(raw, altchars=b"-_", validate=True)).decode() != raw:
            raise ValueError
        return model.model_validate_json(_cipher(scope).decrypt(raw.encode()), strict=True)
    except InvalidToken, ValueError:
        raise HTTPException(400, "Invalid page cursor") from None
