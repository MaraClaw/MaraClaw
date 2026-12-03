"""Per-user budget of the ClawHub search proxy.

A fixed one-minute window on the shared limiter (``app.core.rate_limit``). Every search that reaches the limiter counts,
whether or not ClawHub answers it, and a spent budget is the shared 429 with ``Retry-After``. When Redis cannot answer the
search is allowed: the limiter is a brake on the ClawHub key's quota, not the authorization.
"""

from typing import Final
from uuid import UUID

from app.core.rate_limit import Limit, enforce

SEARCHES_PER_WINDOW: Final = 30
WINDOW_SECONDS: Final = 60


async def throttle_clawhub_search(user_id: str | UUID) -> None:
    """Charge one search to ``user_id``; runs before the tenant key lookup and any upstream call."""
    await enforce(Limit("clawhub:search:user", str(user_id), SEARCHES_PER_WINDOW, WINDOW_SECONDS))
