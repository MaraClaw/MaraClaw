"""Why no OKR report model wrote the report, and whether a shorter request or another attempt can help."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Final

from app.records.llm import LLMModelRecord
from app.services.llm.retry_policy import LLMHTTPError

# How providers answer a prompt beyond their model's context window. Each one words the body differently.
REQUEST_REJECTED_STATUSES = frozenset({400, 413, 422})
# The wordings of the registered providers. One that is missing here only costs retries: billing and key problems
# also arrive as a 400, and those can be lifted while the execution waits.
_TOO_LONG: Final = re.compile(
    r"context[ _](length|window|size)|prompt (is |tokens )?too long|prompt exceeds max|maximum prompt length"
    r"|input length|input token count|model token limit|maximum model length",
    re.IGNORECASE,
)


class ReportModelsFailedError(RuntimeError):
    """A model was asked and none wrote the report.

    ``rejecting`` holds the models that turned down the request itself, ``too_long`` those that said it is too long.
    """

    def __init__(self, failures: Sequence[tuple[LLMModelRecord, Exception]]) -> None:
        super().__init__("All configured OKR report models failed")
        rejections = [
            (model, error)
            for model, error in failures
            if isinstance(error, LLMHTTPError) and error.status_code in REQUEST_REJECTED_STATUSES
        ]
        self.rejecting: tuple[LLMModelRecord, ...] = tuple(model for model, _ in rejections)
        self.too_long: tuple[LLMModelRecord, ...] = tuple(
            model for model, error in rejections if error.status_code == 413 or _TOO_LONG.search(str(error))
        )


class ReportTooLongError(RuntimeError):
    """Every configured model finds even the shortest source data too long, so another attempt cannot succeed."""

    def __init__(self) -> None:
        super().__init__("Even the shortest OKR report request is too long for every configured model")
