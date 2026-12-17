"""A deep page reads a page and one row, not the history before its cursor."""

from typing import Any, cast

import pytest
from tests.approval_fixtures import ApprovalWorld, world
from tests.approval_page_fixtures import (
    T0,
)

from app.db.connection import DbConnection, Params, Row

__all__ = ["world"]


@pytest.mark.parametrize(
    ("status_filter", "index"),
    [("", "ix_approval_requests_agent_page"), ("pending", "ix_approval_requests_agent_pending_page")],
)
async def test_a_deep_agent_page_seeks_its_index_instead_of_reading_the_rows_before_it(
    world: ApprovalWorld, monkeypatch: pytest.MonkeyPatch, status_filter: str, index: str
) -> None:
    # Given six thousand decisions of one agent, one in forty still pending, and fresh statistics.
    await world.db.execute(
        "INSERT INTO approval_requests (id, agent_id, action_type, details, status, created_at) "
        "SELECT gen_random_uuid(), %(agent)s, 'write_workspace_files', '{}'::json, "
        "CASE WHEN g %% 40 = 0 THEN 'pending'::approval_status_enum ELSE 'approved'::approval_status_enum END, "
        "%(t0)s - (g %% 700) * interval '1 second' FROM generate_series(1, 6000) AS g",
        {"agent": world.agent.id, "t0": T0},
    )
    await world.db.execute("ANALYZE approval_requests")
    seen: list[tuple[str, Params]] = []
    fetch_all = DbConnection.fetchall

    async def spy(self: DbConnection, query: str, params: Params = None) -> list[Row]:
        seen.append((query, params))
        return await fetch_all(self, query, params)

    first = (await world.get("agents", page=True, limit=20, status_filter=status_filter or None)).json()
    # When the second page is read.
    with monkeypatch.context() as patch:
        patch.setattr(DbConnection, "fetchall", spy)
        second = await world.get(
            "agents", page=True, limit=20, cursor=first["next_cursor"], status_filter=status_filter or None
        )
    assert second.status_code == 200
    query, params = next(entry for entry in reversed(seen) if "FROM approval_requests" in entry[0])
    explained = await world.db.fetchone(f"EXPLAIN (ANALYZE, FORMAT JSON) {query}", params)
    assert explained is not None
    nodes = _plan_nodes(explained["QUERY PLAN"])
    shape = [
        (n["Node Type"], n.get("Index Name"), n.get("Index Cond"), n.get("Filter"), n.get("Actual Rows")) for n in nodes
    ]
    # Then one index scan seeks past the cursor and stops after the page and one more row: no sort, no filtered rows.
    assert not [node for node in nodes if "Sort" in str(node["Node Type"])], shape
    scans = [node for node in nodes if node.get("Index Name") == index]
    assert len(scans) == 1, shape
    assert "ROW(COALESCE(created_at" in str(scans[0].get("Index Cond")), shape
    assert scans[0].get("Filter") is None, shape
    assert scans[0]["Actual Rows"] == 21, shape


async def test_a_deep_scoped_page_reads_only_what_the_page_needs(
    world: ApprovalWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given six thousand decisions across the creator's agents and fresh statistics.
    fleet = [world.agent, await world.add_agent(world.user)]
    for agent in fleet:
        await world.db.execute(
            "INSERT INTO approval_requests (id, agent_id, action_type, details, status, created_at) "
            "SELECT gen_random_uuid(), %(agent)s, 'write_workspace_files', '{}'::json, 'approved', "
            "%(t0)s - (g %% 700) * interval '1 second' FROM generate_series(1, 3000) AS g",
            {"agent": agent.id, "t0": T0},
        )
    await world.db.execute("ANALYZE approval_requests")
    seen: list[tuple[str, Params]] = []
    fetch_all = DbConnection.fetchall

    async def spy(self: DbConnection, query: str, params: Params = None) -> list[Row]:
        seen.append((query, params))
        return await fetch_all(self, query, params)

    first = (await world.get("enterprise", page=True, limit=20)).json()
    # When the second page is read.
    with monkeypatch.context() as patch:
        patch.setattr(DbConnection, "fetchall", spy)
        second = await world.get("enterprise", page=True, limit=20, cursor=first["next_cursor"])
    assert second.status_code == 200
    query, params = next(entry for entry in reversed(seen) if "FROM approval_requests" in entry[0])
    explained = await world.db.fetchone(f"EXPLAIN (ANALYZE, FORMAT JSON) {query}", params)
    assert explained is not None
    nodes = _plan_nodes(explained["QUERY PLAN"])
    shape = [
        (n["Node Type"], n.get("Index Name"), n.get("Index Cond"), n.get("Filter"), n.get("Actual Rows")) for n in nodes
    ]
    # Then the approvals are only read through each agent's seek index, and no step of the plan handles more than a
    # page and one row per agent, however long the history behind the cursor is.
    scans = [node for node in nodes if node.get("Relation Name") == "approval_requests"]
    assert scans, shape
    assert {node.get("Index Name") for node in scans} == {"ix_approval_requests_agent_page"}, shape
    assert all("ROW(COALESCE(created_at" in str(node.get("Index Cond")) for node in scans), shape
    assert max(node["Actual Rows"] * node["Actual Loops"] for node in nodes) <= len(fleet) * 21, shape


def _plan_nodes(plan: object) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    stack = [cast("list[dict[str, Any]]", plan)[0]["Plan"]]
    while stack:
        node = stack.pop(0)
        found.append(node)
        stack.extend(node.get("Plans", []))
    return found
