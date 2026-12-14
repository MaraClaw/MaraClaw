from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

import pytest

from app.core.notification_kinds import NotificationKind
from app.dao.notification_dao import notification_dao
from notification_db_fakes import NotificationConnection, notification_db

__all__ = ["notification_db"]

USER_ID = UUID(int=100)
pytestmark = pytest.mark.usefixtures("notification_db")
RETAINED_SCOPE = (
    "NOT EXISTS(SELECT 1 FROM company_transfer_retained_agents r "
    "WHERE notifications.agent_id=r.agent_id OR notifications.ref_id=r.agent_id "
    "OR notifications.ref_id IN (SELECT id FROM tasks WHERE agent_id=r.agent_id) "
    "OR notifications.ref_id IN (SELECT id FROM approval_requests WHERE agent_id=r.agent_id) "
    "OR notifications.link LIKE '%%' || r.agent_id::text || '%%')"
)


@pytest.mark.parametrize(
    "types",
    [
        None,
        [],
        [NotificationKind.BROADCAST],
        [NotificationKind.APPROVAL_PENDING, NotificationKind.COMPANY_ADMISSION_PENDING],
    ],
)
async def test_bulk_read_predicates_include_user_unread_and_optional_types(
    notification_db: NotificationConnection,
    types: list[NotificationKind] | None,
) -> None:
    # Given / When
    await notification_dao.mark_all_read_for_user(USER_ID, types=types)
    # Then
    query, params = notification_db.executed[0]
    expected = (
        "UPDATE notifications SET is_read = TRUE WHERE user_id = %(user_id)s "
        "AND is_read IS FALSE AND archived_at IS NULL"
    )
    expected += " AND " + RETAINED_SCOPE
    if types is not None:
        expected += " AND type = ANY(%(types)s)"
    assert query == expected
    assert params == (
        {"user_id": USER_ID} if types is None else {"user_id": USER_ID, "types": [kind.value for kind in types]}
    )
    if types is not None:
        bound_types = params["types"]
        assert isinstance(bound_types, list)
        assert all(type(value) is str for value in bound_types)


@pytest.mark.parametrize("types", [None, [], [NotificationKind.BROADCAST]])
@pytest.mark.parametrize("unread_only", [False, True])
@pytest.mark.parametrize("view", ["active", "archived"])
async def test_list_predicates_and_order_are_stable_and_parameterized(
    notification_db: NotificationConnection,
    types: list[NotificationKind] | None,
    unread_only: bool,
    view: Literal["active", "archived"],
) -> None:
    # Given / When
    result = await notification_dao.list_for_user(
        USER_ID, types=types, unread_only=unread_only, view=view, limit=7, offset=50
    )
    # Then
    query, params = notification_db.executed[0]
    where = "user_id = %(user_id)s AND " + RETAINED_SCOPE
    where += " AND archived_at IS NULL" if view == "active" else " AND archived_at IS NOT NULL"
    if unread_only:
        where += " AND is_read IS FALSE"
    if types is not None:
        where += " AND type = ANY(%(types)s)"
    assert f"WHERE {where} ORDER BY created_at DESC, id DESC OFFSET %(offset)s LIMIT %(limit)s" in query
    assert params == {
        "user_id": USER_ID,
        "limit": 7,
        "offset": 50,
        **({} if types is None else {"types": [kind.value for kind in types]}),
    }
    if types is not None:
        bound_types = params["types"]
        assert isinstance(bound_types, list)
        assert all(type(value) is str for value in bound_types)
    assert result == []


@pytest.mark.parametrize("types", [None, [], [NotificationKind.BROADCAST]])
async def test_count_predicates_match_bulk_scope(
    notification_db: NotificationConnection, types: list[NotificationKind] | None
) -> None:
    # Given / When
    result = await notification_dao.count_unread_for_user(USER_ID, types=types)
    # Then
    query, params = notification_db.executed[0]
    expected = (
        "SELECT COUNT(*) FROM notifications WHERE user_id = %(user_id)s AND is_read IS FALSE AND archived_at IS NULL"
    )
    expected += " AND " + RETAINED_SCOPE
    if types is not None:
        expected += " AND type = ANY(%(types)s)"
    assert query == expected
    assert params == (
        {"user_id": USER_ID} if types is None else {"user_id": USER_ID, "types": [kind.value for kind in types]}
    )
    if types is not None:
        bound_types = params["types"]
        assert isinstance(bound_types, list)
        assert all(type(value) is str for value in bound_types)
    assert result == 0


@pytest.mark.parametrize("types", [None, [], [NotificationKind.BROADCAST]])
@pytest.mark.parametrize("unread_only", [False, True])
@pytest.mark.parametrize("view", ["active", "archived"])
@pytest.mark.parametrize("seek", [False, True])
async def test_page_seeks_tuple_with_lookahead_under_every_filter(
    notification_db: NotificationConnection,
    types: list[NotificationKind] | None,
    unread_only: bool,
    view: Literal["active", "archived"],
    seek: bool,
) -> None:
    # Given
    boundary = (datetime(2026, 10, 23, 12, 0, 0, 123456, tzinfo=UTC), UUID(int=30))
    # When
    result = await notification_dao.list_page_for_user(
        USER_ID, types=types, unread_only=unread_only, view=view, limit=7, before=boundary if seek else None
    )
    # Then
    query, params = notification_db.executed[0]
    assert "user_id = %(user_id)s AND " + RETAINED_SCOPE in query
    assert ("archived_at IS NULL" if view == "active" else "archived_at IS NOT NULL") in query
    assert ("is_read IS FALSE" in query) is unread_only
    assert ("type = ANY(%(types)s)" in query) is (types is not None)
    assert ("(created_at, id) < (%(before_created_at)s, %(before_id)s)" in query) is seek
    assert query.endswith("ORDER BY created_at DESC, id DESC LIMIT %(limit)s")
    assert "OFFSET" not in query
    assert params == {
        "user_id": USER_ID,
        "limit": 8,
        **({} if types is None else {"types": [kind.value for kind in types]}),
        **({"before_created_at": boundary[0], "before_id": boundary[1]} if seek else {}),
    }
    assert result == []


async def test_selected_unread_locks_distinct_rows_in_order_before_updating(
    notification_db: NotificationConnection,
) -> None:
    # Given no matching rows: validating even one missing selector must prevent every write.
    ids = [UUID(int=2), UUID(int=1), UUID(int=2)]
    # When
    accepted = await notification_dao.mark_selected_unread_for_user(ids, USER_ID)
    # Then the ordered lock query binds deduplicated IDs, with ownership and visibility.
    assert accepted is False
    assert len(notification_db.executed) == 1
    query, params = notification_db.executed[0]
    assert query.startswith("SELECT id FROM notifications WHERE id = ANY(%(ids)s) AND user_id = %(user_id)s AND ")
    assert RETAINED_SCOPE in query
    assert query.endswith("ORDER BY id FOR UPDATE")
    assert params == {"ids": [UUID(int=1), UUID(int=2)], "user_id": USER_ID}


async def test_unread_snapshot_counts_every_filter_in_one_statement_over_the_count_scope(
    notification_db: NotificationConnection,
) -> None:
    # Given the scalar count's predicate for the same member.
    await notification_dao.count_unread_for_user(USER_ID)
    scalar_query, _ = notification_db.executed.pop()
    filters: dict[str, list[NotificationKind] | None] = {
        "all": None,
        "none": [],
        "broadcast": [NotificationKind.BROADCAST],
        "approval": [NotificationKind.APPROVAL_PENDING, NotificationKind.COMPANY_ADMISSION_PENDING],
    }
    # When
    result = await notification_dao.count_unread_snapshot_for_user(USER_ID, filters)
    # Then one statement counts every filter, each over exactly the scalar count's rows.
    assert len(notification_db.executed) == 1
    query, params = notification_db.executed[0]
    assert query == (
        "SELECT COUNT(*) AS count_0, COUNT(*) FILTER (WHERE type = ANY(%(types_1)s)) AS count_1, "
        "COUNT(*) FILTER (WHERE type = ANY(%(types_2)s)) AS count_2, "
        "COUNT(*) FILTER (WHERE type = ANY(%(types_3)s)) AS count_3 "
        "FROM notifications WHERE " + scalar_query.partition(" WHERE ")[2]
    )
    assert params == {
        "user_id": USER_ID,
        "types_1": [],
        "types_2": ["broadcast"],
        "types_3": ["approval_pending", "company_admission_pending"],
    }
    for name in ("types_2", "types_3"):
        bound_types = params[name]
        assert isinstance(bound_types, list)
        assert all(type(value) is str for value in bound_types)
    assert result == {"all": 0, "none": 0, "broadcast": 0, "approval": 0}
