"""Offline stand-ins for the department directory pages: an in-memory ``list_page`` and a page walker."""

from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from app.api import departments
from app.dao.department_page import DepartmentPage, DepartmentPosition, DepartmentWindow
from app.records.org_department import OrgDepartmentRecord


def seed_departments(rows: dict[UUID, OrgDepartmentRecord], tenant_id: UUID, *names: str) -> list[OrgDepartmentRecord]:
    """Add one department per name to ``rows``; each description names it, so the admin view shows more than options."""
    added = [
        OrgDepartmentRecord(
            id=uuid4(), tenant_id=tenant_id, name=name, description=f"{name} work", created_at=datetime.now(UTC)
        )
        for name in names
    ]
    rows.update((row.id, row) for row in added)
    return added


def memory_pages(monkeypatch: pytest.MonkeyPatch, rows: dict[UUID, OrgDepartmentRecord]) -> AsyncMock:
    """Answer ``list_page`` from ``rows`` the way its SQL does, and record every window it is asked for.

    One company, a literal case-insensitive name search, ``(lower(name), id)`` order, a seek strictly after the position.
    """

    async def list_page(window: DepartmentWindow) -> DepartmentPage:
        def order(row: OrgDepartmentRecord) -> tuple[str, UUID]:
            return row.name.lower(), row.id

        wanted = sorted(
            (
                row
                for row in rows.values()
                if row.tenant_id == window.tenant_id
                and (window.search is None or window.search.lower() in row.name.lower())
            ),
            key=order,
        )
        if window.after is not None:
            boundary = (window.after.name.lower(), window.after.id)
            wanted = [row for row in wanted if order(row) > boundary]
        kept = wanted[: window.limit]
        last = kept[-1] if len(wanted) > window.limit else None
        return DepartmentPage(kept, None if last is None else DepartmentPosition(name=last.name, id=last.id))

    reader = AsyncMock(side_effect=list_page)
    monkeypatch.setattr(departments.org_department_dao, "list_page", reader)
    return reader


def walk(client: TestClient, path: str, **params: str | int) -> list[dict[str, Any]]:
    """Follow ``next_cursor`` from the first page to the last; each page's JSON body."""
    pages: list[dict[str, Any]] = []
    cursor: str | None = None
    for _ in range(60):
        response = client.get(path, params={**params, **({} if cursor is None else {"cursor": cursor})})
        assert response.status_code == 200, response.text
        pages.append(response.json())
        next_cursor = pages[-1]["next_cursor"]
        assert next_cursor is None or isinstance(next_cursor, str)
        cursor = next_cursor
        if cursor is None:
            return pages
    raise AssertionError("A directory walk must end")
