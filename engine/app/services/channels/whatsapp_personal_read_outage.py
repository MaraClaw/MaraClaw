from app.db.errors import overload_error
from app.services.channels.whatsapp_personal_protocol import AuthReadOperation


class AuthReadUnavailableError(Exception):
    """A key read failed on a temporary database overload: the stored keys were neither judged nor changed."""

    def __init__(self, operation: AuthReadOperation) -> None:
        super().__init__(operation)
        self.operation: AuthReadOperation = operation


def read_outage(error: Exception, operation: AuthReadOperation) -> AuthReadUnavailableError | None:
    """The typed outage for a busy pool, a canceled statement or a lock timeout; ``None`` for every other failure."""
    return AuthReadUnavailableError(operation) if overload_error(error) is not None else None
