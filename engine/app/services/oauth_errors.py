"""Token-endpoint classification shared by the Grok and ChatGPT clients."""

from typing import Final

from app.core.json_types import JsonObject, is_str_dict, json_as_str

# OpenAI's refresh refusals: the refresh token was already used (it rotates), has expired, or was revoked.
REFRESH_TOKEN_ERRORS: Final = frozenset({"refresh_token_expired", "refresh_token_reused", "refresh_token_invalidated"})

# The identity provider says the grant itself is dead (invalid, revoked, expired, or the client may not use it) or the
# request is malformed, so presenting the same refresh token again cannot succeed. Anything else may pass on its own: a
# network error, a timeout, 429, 5xx, `temporarily_unavailable` and `server_error`. Whether the refresh token may be
# presented again is another question: see ``answer_leaves_grant_unknown``.
TERMINAL_GRANT_ERRORS: Final = (
    frozenset(
        {"invalid_grant", "invalid_client", "invalid_request", "unauthorized_client", "access_denied", "expired_token"}
    )
    | REFRESH_TOKEN_ERRORS
)


def token_error_code(payload: JsonObject) -> str:
    """The error code of a failed token response: flat (``{"error": "invalid_grant"}``) or, for OpenAI, nested
    (``{"error": {"code": "refresh_token_reused"}}``)."""
    error = payload.get("error")
    return json_as_str(error.get("code") if is_str_dict(error) else error) or ""


def is_terminal_grant_error(status: int, error: str) -> bool:
    """Whether a failed token response ends the login; a 429 or 5xx never does, whatever its body says.

    A 401 always does: the provider refuses the refresh token itself, and OpenAI's own Codex CLI treats every refresh
    401 as permanent.
    """
    if status >= 500 or status == 429:
        return False
    return status == 401 or error in TERMINAL_GRANT_ERRORS


def answer_leaves_grant_unknown(status: int, *, got_tokens: bool) -> bool:
    """Whether a token response leaves it open that the provider spent the refresh token it was sent.

    Tokens in hand settle it, and so does a 4xx (a 429 included): the provider refused the request, which spends
    nothing. A 2xx without usable tokens, a redirect or a 5xx says nothing either way: the provider may have rotated
    the token before it failed, or before its answer was lost.
    """
    refused = 400 <= status < 500
    return not (got_tokens or refused)
