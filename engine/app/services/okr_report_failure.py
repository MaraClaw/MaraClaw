"""Why no OKR report model wrote the report, and which of them may accept a shorter request."""

from __future__ import annotations

from collections.abc import Sequence

from app.records.llm import LLMModelRecord
from app.services.llm.retry_policy import LLMHTTPError

# How providers answer a prompt beyond their model's context window. Each one words the body differently.
REQUEST_REJECTED_STATUSES = frozenset({400, 413, 422})


class ReportModelsFailedError(RuntimeError):
    """A model was asked and none wrote the report; ``rejecting`` holds those that turned down the request itself."""

    def __init__(self, failures: Sequence[tuple[LLMModelRecord, Exception]]) -> None:
        super().__init__("All configured OKR report models failed")
        self.rejecting: tuple[LLMModelRecord, ...] = tuple(
            model
            for model, error in failures
            if isinstance(error, LLMHTTPError) and error.status_code in REQUEST_REJECTED_STATUSES
        )
