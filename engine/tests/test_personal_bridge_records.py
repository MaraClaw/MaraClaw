from dataclasses import asdict
from datetime import UTC, datetime
from unittest.mock import Mock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.records.whatsapp_personal import PersonalConnection
from app.records.zalo_personal import ZaloConnection

_CONNECTIONS = [
    pytest.param(
        PersonalConnection(
            uuid4(), uuid4(), uuid4(), uuid4(), uuid4(), uuid4(), uuid4(), 1, "connected", True, datetime.now(UTC)
        ),
        id="whatsapp",
    ),
    pytest.param(
        ZaloConnection(
            uuid4(), uuid4(), uuid4(), uuid4(), uuid4(), uuid4(), uuid4(), 1, "connected", True, datetime.now(UTC)
        ),
        id="zalo",
    ),
]


def _joined_row(connection: PersonalConnection | ZaloConnection) -> dict[str, object]:
    # The joined read also returns these two columns, which the record does not declare.
    return {**asdict(connection), "updated_at": datetime.now(UTC), "extra_config": {"runtime": {"retries": 1}}}


@pytest.mark.parametrize("connection", _CONNECTIONS)
def test_reading_rows_builds_no_validator(
    monkeypatch: pytest.MonkeyPatch, connection: PersonalConnection | ZaloConnection
) -> None:
    # Given: a joined row, and a record module that fails if it builds another validator.
    row = _joined_row(connection)
    monkeypatch.setattr(
        f"{type(connection).__module__}.TypeAdapter", Mock(side_effect=AssertionError("a validator was built"))
    )

    # When: the row is read a hundred times.
    records = [type(connection).from_row(row) for _ in range(100)]

    # Then: every record equals the connection, so the undeclared columns were ignored.
    assert records == [connection] * 100


@pytest.mark.parametrize("connection", _CONNECTIONS)
def test_an_invalid_row_is_refused(connection: PersonalConnection | ZaloConnection) -> None:
    # Given: a row with an unknown state and a row without its config_id.
    row = _joined_row(connection)
    unknown_state = {**row, "state": "unknown"}
    no_config = {name: value for name, value in row.items() if name != "config_id"}

    for invalid, field, kind in ((unknown_state, "state", "literal_error"), (no_config, "config_id", "missing")):
        # When: the row is read.
        with pytest.raises(ValidationError) as refused:
            type(connection).from_row(invalid)

        # Then: the error names the field.
        assert [(error["loc"], error["type"]) for error in refused.value.errors()] == [((field,), kind)]
