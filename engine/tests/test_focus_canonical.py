import unicodedata
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from app.core.domain.focus import FocusKind, FocusStatus
from app.records.agent import AgentRecord
from app.records.focus import AgentFocusItemRecord
from app.records.okr import OKRKeyResultRecord, OKRObjectiveRecord, OKRProgressLogRecord
from app.services import focus_service, okr_scheduler
from app.services.agent_tool_exec import _agent_tool_exec_storage as storage
from app.services.agent_tool_exec.registry import ToolArguments


class FocusDAO:
    def __init__(self, rows: Sequence[AgentFocusItemRecord] = ()) -> None:
        self.rows: list[AgentFocusItemRecord] = list(rows)

    async def list_for_agent(self, agent_id: UUID, *, include_completed: bool = True) -> list[AgentFocusItemRecord]:
        return [r for r in self.rows if r.agent_id == agent_id and (include_completed or r.status != "completed")]

    async def get_by_key(self, agent_id: UUID, key: str) -> AgentFocusItemRecord | None:
        return next((r for r in self.rows if r.agent_id == agent_id and r.key == key), None)

    async def max_sort_order(self, agent_id: UUID) -> int:
        return max((r.sort_order for r in self.rows if r.agent_id == agent_id), default=0)

    async def create(self, *, obj_in: Mapping[str, object]) -> AgentFocusItemRecord:
        row = AgentFocusItemRecord.from_row({"id": uuid4(), **obj_in})
        self.rows.append(row)
        return row

    async def update(self, *, db_obj: AgentFocusItemRecord, obj_in: Mapping[str, object]) -> AgentFocusItemRecord:
        for key, value in obj_in.items():
            setattr(db_obj, key, value)
        return db_obj

    async def count_for_agent(self, agent_id: UUID) -> int:
        return len(await self.list_for_agent(agent_id))

    async def bulk_insert_ignore(self, rows: list[dict[str, object]]) -> int:
        for row in rows:
            await self.create(obj_in=row)
        return len(rows)


@pytest.mark.parametrize("operation", ["list", "render", "upsert", "complete"])
async def test_legacy_file_does_not_create_focus_rows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, operation: str
) -> None:
    # Given: an empty canonical store and an importable historical file.
    agent_id = uuid4()
    workspace = tmp_path / str(agent_id)
    workspace.mkdir()
    (workspace / "focus.md").write_text("# Focus\n- [ ] historical: must not import\n", encoding="utf-8")
    dao = FocusDAO()
    monkeypatch.setattr(focus_service, "agent_focus_item_dao", dao)
    monkeypatch.setattr(focus_service, "WORKSPACE_ROOT", tmp_path, raising=False)

    # When: a current focus operation runs.
    match operation:
        case "list":
            assert await focus_service.list_focus_items(agent_id) == []
        case "render":
            assert await focus_service.render_focus_context(agent_id) == ""
        case "upsert":
            await focus_service.upsert_focus_item(agent_id, key="current", description="DB focus")
        case "complete":
            assert await focus_service.complete_focus_item(agent_id, key="historical") is None
        case _:
            raise AssertionError(operation)

    # Then: only an explicitly requested canonical item can be created.
    assert [row.key for row in dao.rows] == (["current"] if operation == "upsert" else [])


async def test_focus_list_filters_completed_and_other_agents(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given: active, completed and foreign focus records.
    agent_id = uuid4()
    dao = FocusDAO(
        [
            AgentFocusItemRecord(uuid4(), agent_id, "active"),
            AgentFocusItemRecord(uuid4(), agent_id, "done", status=FocusStatus.COMPLETED),
            AgentFocusItemRecord(uuid4(), uuid4(), "foreign"),
        ]
    )
    monkeypatch.setattr(focus_service, "agent_focus_item_dao", dao)
    # When: only current items are requested.
    rows = await focus_service.list_focus_items(agent_id, include_completed=False)
    # Then: completion and agent scope are preserved.
    assert [row["key"] for row in rows] == ["active"]


async def test_focus_update_merges_metadata_and_reopens_item(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given: an existing completed canonical item.
    agent_id = uuid4()
    item = AgentFocusItemRecord(uuid4(), agent_id, "ship", status=FocusStatus.COMPLETED, item_metadata={"kept": 1})
    dao = FocusDAO([item])
    monkeypatch.setattr(focus_service, "agent_focus_item_dao", dao)
    # When: the item is updated through the current service.
    result = await focus_service.upsert_focus_item(
        agent_id, key="ship", title="Launch", description="Deliver release", metadata={"added": 2}
    )
    # Then: it is updated, not duplicated, with metadata retained.
    assert len(dao.rows) == 1
    assert result["id"] == str(item.id)
    assert (result["title"], result["description"], result["status"], result["completed_at"]) == (
        "Launch",
        "Deliver release",
        "in_progress",
        None,
    )
    assert result["metadata"] == {"kept": 1, "added": 2}


MULTILINGUAL_PAIRS = [
    pytest.param("Gửi báo cáo tuần", "Gọi báo cáo tuần", id="vietnamese"),
    pytest.param("주간 보고서 보내기", "고객에게 전화하기", id="korean"),
    pytest.param("Gửi báo cáo 12", "Gửi báo cáo 1 2", id="number-runs"),
    pytest.param("रिपोर्ट भेजें", "रीपोर्ट भेजें", id="combining-marks"),
]


@pytest.mark.parametrize("kind", [FocusKind.NORMAL, FocusKind.SYSTEM])
@pytest.mark.parametrize(("sent", "other"), MULTILINGUAL_PAIRS)
async def test_keyless_multilingual_descriptions_keep_separate_rows(
    monkeypatch: pytest.MonkeyPatch, sent: str, other: str, kind: FocusKind
) -> None:
    # Given: an empty store and two different non-ASCII descriptions saved without a key.
    agent_id = uuid4()
    dao = FocusDAO()
    monkeypatch.setattr(focus_service, "agent_focus_item_dao", dao)
    # When: both are upserted.
    first = await focus_service.upsert_focus_item(agent_id, key=None, description=sent, kind=kind)
    second = await focus_service.upsert_focus_item(agent_id, key=None, description=other, kind=kind)
    # Then: neither overwrites the other, and the system namespace is kept.
    assert first["id"] != second["id"]
    assert {row.description for row in dao.rows} == {sent, other}
    assert all(row.key.startswith("system:") == (kind == "system") for row in dao.rows)


@pytest.mark.parametrize(("sent", "other"), MULTILINGUAL_PAIRS)
async def test_keyless_multilingual_repeat_keeps_row_and_key(
    monkeypatch: pytest.MonkeyPatch, sent: str, other: str
) -> None:
    # Given: an old lossy-slug row holds a different description, then the first description is saved.
    agent_id = uuid4()
    legacy = AgentFocusItemRecord(uuid4(), agent_id, focus_service.slugify_focus_key(sent), description=other)
    dao = FocusDAO([legacy])
    monkeypatch.setattr(focus_service, "agent_focus_item_dao", dao)
    first = await focus_service.upsert_focus_item(agent_id, key=None, description=sent)
    # When: the colliding legacy row is deleted and the description is repeated with other case, spacing,
    # punctuation and form.
    dao.rows.remove(legacy)
    variant = unicodedata.normalize("NFD", f"  {sent.upper().replace(' ', '  ')}. ")
    repeated = await focus_service.upsert_focus_item(agent_id, key=None, description=variant)
    # Then: the same row and key are updated instead of creating a second row.
    assert (repeated["id"], repeated["key"]) == (first["id"], first["key"])
    assert len(dao.rows) == 1


@pytest.mark.parametrize(("sent", "other"), MULTILINGUAL_PAIRS)
async def test_keyless_multilingual_reuses_only_its_own_legacy_row(
    monkeypatch: pytest.MonkeyPatch, sent: str, other: str
) -> None:
    # Given: a completed row that the old lossy slug stored for the first description.
    agent_id = uuid4()
    key = focus_service.slugify_focus_key(sent)
    legacy = AgentFocusItemRecord(uuid4(), agent_id, key, description=sent, status=FocusStatus.COMPLETED)
    monkeypatch.setattr(focus_service, "agent_focus_item_dao", FocusDAO([legacy]))
    # When: that description is repeated with other spacing and punctuation, then a different one is saved.
    variant = f" {sent.replace(' ', '  ')}. "
    reused = await focus_service.upsert_focus_item(agent_id, key=None, description=variant)
    separate = await focus_service.upsert_focus_item(agent_id, key=None, description=other)
    # Then: the legacy row keeps its key and description and reopens; the other description gets its own row.
    assert (reused["id"], reused["key"], reused["status"]) == (str(legacy.id), key, "in_progress")
    assert separate["id"] != reused["id"]
    assert legacy.description == variant.strip()


@pytest.mark.parametrize("description", ["Ship the release!", "发布版本 2"])
async def test_keyless_ascii_and_cjk_descriptions_keep_the_legacy_address(
    monkeypatch: pytest.MonkeyPatch, description: str
) -> None:
    # Given: an empty store.
    monkeypatch.setattr(focus_service, "agent_focus_item_dao", FocusDAO())
    # When: a description fully covered by the legacy slug allowlist is saved without a key.
    result = await focus_service.upsert_focus_item(uuid4(), key=None, description=description)
    # Then: its address is still the plain legacy slug.
    assert result["key"] == focus_service.slugify_focus_key(description)


async def test_explicit_key_controls_a_multilingual_description(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given: an item stored under an explicit key.
    agent_id = uuid4()
    item = AgentFocusItemRecord(uuid4(), agent_id, "weekly", description="old")
    dao = FocusDAO([item])
    monkeypatch.setattr(focus_service, "agent_focus_item_dao", dao)
    # When: it is updated with a non-ASCII description and the same key.
    result = await focus_service.upsert_focus_item(agent_id, key="weekly", description="Gửi báo cáo tuần")
    # Then: the explicit key still addresses that row.
    assert (result["id"], result["key"], len(dao.rows)) == (str(item.id), "weekly", 1)


async def test_complete_focus_scopes_the_update(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given: two agents have the same focus key.
    agent_id = uuid4()
    own = AgentFocusItemRecord(uuid4(), agent_id, "ship")
    foreign = AgentFocusItemRecord(uuid4(), uuid4(), "ship")
    monkeypatch.setattr(focus_service, "agent_focus_item_dao", FocusDAO([own, foreign]))
    # When: the first agent completes its focus.
    result = await focus_service.complete_focus_item(agent_id, key="ship")
    # Then: the foreign record is untouched.
    assert result is not None
    assert result["status"] == "completed"
    assert result["completed_at"] is not None
    assert foreign.status == "in_progress"


async def test_render_focus_uses_db_items_and_caps_completed(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given: active, system and thirteen completed canonical records.
    agent_id = uuid4()
    rows = [
        AgentFocusItemRecord(uuid4(), agent_id, "ship", description="Release", title="Launch"),
        AgentFocusItemRecord(uuid4(), agent_id, "system:okr", description="Report", kind=FocusKind.SYSTEM),
        *[AgentFocusItemRecord(uuid4(), agent_id, f"done{i}", status=FocusStatus.COMPLETED) for i in range(13)],
    ]
    monkeypatch.setattr(focus_service, "agent_focus_item_dao", FocusDAO(rows))
    # When: context is rendered.
    result = await focus_service.render_focus_context(agent_id)
    # Then: canonical keys appear with only the twelve most recent completed items.
    assert "(ship): Release" in result
    assert "system:okr: Report" in result
    assert "done11:" in result
    assert "done12:" not in result


def _completed_at_hour(agent_id: UUID, hour: int) -> AgentFocusItemRecord:
    return AgentFocusItemRecord(
        uuid4(),
        agent_id,
        f"done{hour}",
        status=FocusStatus.COMPLETED,
        completed_at=datetime(2026, 1, 1, hour, tzinfo=UTC),
    )


async def _list_focus_tool(agent_id: UUID, arguments: ToolArguments) -> str:
    result = storage.list_focus_items(
        arguments=arguments, agent_id=agent_id, user_id=agent_id, session_id="focus", on_output=None
    )
    assert not isinstance(result, str)
    return await result


async def test_list_focus_tool_keeps_open_items_and_latest_completed(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given: thirteen open items and sixteen completed ones, stored in an order that differs from completion time.
    agent_id = uuid4()
    undated = AgentFocusItemRecord(uuid4(), agent_id, "undated", status=FocusStatus.COMPLETED)
    completed = [_completed_at_hour(agent_id, hour) for hour in [*range(0, 15, 2), *range(1, 15, 2)]]
    open_items = [AgentFocusItemRecord(uuid4(), agent_id, f"open{i}") for i in range(12)]
    system_item = AgentFocusItemRecord(uuid4(), agent_id, "system:okr", kind=FocusKind.SYSTEM)
    dao = FocusDAO([undated, *completed, *open_items, system_item])
    monkeypatch.setattr(focus_service, "agent_focus_item_dao", dao)
    open_lines = [f"- open{i} [in_progress]: open{i}" for i in range(12)]
    open_lines.append("- system:okr [in_progress, system]: system:okr")

    # When: the tool lists with its default arguments.
    shown = await _list_focus_tool(agent_id, {})

    # Then: every open item comes first, then the twelve completed last, newest first, and the rest is counted.
    latest = [f"- done{hour} [completed]: done{hour}" for hour in range(14, 2, -1)]
    assert shown == "\n".join(["Focus items:", *open_lines, *latest, "Older completed items not shown: 4"])

    # And: the service still returns every item, and a list without completed items has no count line.
    assert len(await focus_service.list_focus_items(agent_id)) == 29
    assert await _list_focus_tool(agent_id, {"include_completed": False}) == "\n".join(["Focus items:", *open_lines])


async def test_list_focus_tool_has_no_count_line_at_the_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    # Given: exactly twelve completed items, stored in an order that differs from completion time.
    agent_id = uuid4()
    rows = [_completed_at_hour(agent_id, hour) for hour in [*range(0, 12, 2), *range(1, 12, 2)]]
    monkeypatch.setattr(focus_service, "agent_focus_item_dao", FocusDAO(rows))

    # When: the tool lists them.
    shown = await _list_focus_tool(agent_id, {})

    # Then: all twelve appear, newest first, with no count line.
    latest = [f"- done{hour} [completed]: done{hour}" for hour in range(11, -1, -1)]
    assert shown == "\n".join(["Focus items:", *latest])


@pytest.mark.parametrize(
    ("value", "status", "visible"),
    [
        (100.0, "completed", True),
        (75.0, "on_track", True),
        (50.0, "at_risk", True),
        (20.0, "behind", True),
        (10.0, "on_track", True),
        (75.0, "on_track", False),
    ],
)
async def test_okr_collects_canonical_progress_with_tenant_checks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, value: float, status: str, visible: bool
) -> None:
    # Given: DB progress differs from a stale legacy file; KR visibility is tenant-scoped.
    tenant_id, agent_id, okr_agent_id, kr_id = uuid4(), uuid4(), uuid4(), uuid4()
    objective = OKRObjectiveRecord(uuid4(), tenant_id, "Goal", "company", date(2026, 1, 1), date(2026, 12, 31))
    kr = OKRKeyResultRecord(kr_id, objective.id, "Ship", current_value=10.0)
    description = f"**KR ID**: {kr_id}\n**Current Progress**: {value}\n**This Week**: Released"
    dao = FocusDAO([AgentFocusItemRecord(uuid4(), agent_id, "ship", description=description)])
    monkeypatch.setattr(focus_service, "agent_focus_item_dao", dao)
    workspace = tmp_path / str(agent_id)
    workspace.mkdir()
    (workspace / "focus.md").write_text(f"## KR: stale\n**KR ID**: {kr_id}\n**Current Progress**: 999\n")
    monkeypatch.setattr(focus_service, "WORKSPACE_ROOT", tmp_path, raising=False)
    logs: list[OKRProgressLogRecord] = []

    async def agents(requested_tenant: UUID) -> list[AgentRecord]:
        assert requested_tenant == tenant_id
        return [AgentRecord(agent_id, "Member", uuid4()), AgentRecord(okr_agent_id, "OKR", uuid4())]

    async def get_kr(
        requested_kr: UUID, requested_tenant: UUID
    ) -> tuple[OKRKeyResultRecord, OKRObjectiveRecord] | None:
        assert (requested_kr, requested_tenant) == (kr_id, tenant_id)
        return (kr, objective) if visible else None

    async def update_kr(*, db_obj: OKRKeyResultRecord, obj_in: Mapping[str, object]) -> OKRKeyResultRecord:
        for key, field_value in obj_in.items():
            setattr(db_obj, key, field_value)
        return db_obj

    async def log_progress(*, obj_in: Mapping[str, object]) -> OKRProgressLogRecord:
        row = OKRProgressLogRecord.from_row({"id": uuid4(), **obj_in})
        logs.append(row)
        return row

    monkeypatch.setattr(okr_scheduler.agent_dao, "list_for_tenant", agents)
    monkeypatch.setattr(okr_scheduler.okr_key_result_dao, "get_with_tenant", get_kr)
    monkeypatch.setattr(okr_scheduler.okr_key_result_dao, "update", update_kr)
    monkeypatch.setattr(okr_scheduler.okr_progress_log_dao, "create", log_progress)
    # When: the OKR batch collects current focus progress.
    await okr_scheduler.collect_all_focus_updates(tenant_id, okr_agent_id)
    # Then: only visible, changed KR progress is persisted and logged.
    changed = visible and value != 10.0
    assert (kr.current_value, kr.status) == ((value, status) if changed else (10.0, "on_track"))
    assert len(logs) == int(changed)
    if changed:
        assert (logs[0].previous_value, logs[0].new_value, logs[0].source, logs[0].note) == (
            10.0,
            value,
            "okr_agent",
            "[focus] Released",
        )


@pytest.mark.parametrize(
    "description",
    [
        "ordinary focus",
        "**KR ID**: invalid\n**Current Progress**: 7",
        f"**KR ID**: {uuid4()}\n**Current Progress**: 1.2.3",
    ],
)
def test_okr_ignores_descriptions_without_valid_progress(description: str) -> None:
    # Given / When: a description has no valid KR progress payload.
    result = okr_scheduler._parse_focus_description(description)
    # Then: no update can be emitted.
    assert result == []
