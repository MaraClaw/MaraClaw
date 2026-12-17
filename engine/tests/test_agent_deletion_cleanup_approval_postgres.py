import asyncio
import json

from agent_deletion_fixtures import DeletionScenario, deletion_scenario
from app.api import background_tasks
from app.records.agent_deletion_cleanup import HistoryPiece
from app.services import agent_deletion_cleanup, agent_stops
from app.services.agent_deletion_history import PAGE_PIECES
from app.services.agent_manager import agent_manager
from deletion_history_pg import (
    PAGED_LOGS,
    PLACEHOLDER,
    REFERENCE_EXPORT,
    insert_history,
    record_pages,
    restamped,
    walk_of,
)

__all__ = ["deletion_scenario"]


async def test_approved_delete_replays_after_losing_callback(deletion_scenario: DeletionScenario, monkeypatch):
    # Given an approval request whose post-commit accelerator will not run.
    scenario = deletion_scenario
    agent_id = await scenario.agent("owner")
    workspace = agent_manager._agent_dir(agent_id)
    workspace.mkdir()
    (workspace / "SOUL.md").write_text("Approved history")
    response = await scenario.request("owner", agent_id)
    assert response.status_code == 201
    request_id = str(response.json()["id"])
    monkeypatch.setattr(agent_stops, "schedule_background_task", lambda coroutine, **kwargs: coroutine.close())
    # When the genesis admin approves and a restarted worker consumes the outbox.
    response = await scenario.approve("genesis", request_id)
    assert response.status_code == 200, response.text
    await asyncio.gather(*tuple(background_tasks._tasks))
    assert scenario.runtime_calls == []
    assert not await scenario.agent_exists(agent_id)
    await agent_deletion_cleanup.reconcile_deletion_cleanup()
    await agent_deletion_cleanup.reconcile_deletion_cleanup()
    # Then approval state and one complete archive survive independently of the request process.
    archive = workspace.parent / "archive" / str(agent_id)
    assert (archive / "SOUL.md").read_text() == "Approved history"
    assert json.loads((archive / "task_history.json").read_text())["tasks"] == []
    assert await scenario.rows("SELECT phase, attempts FROM agent_deletion_cleanup") == [
        {"phase": "completed", "attempts": 1}
    ]
    assert scenario.runtime_calls == [("remove", agent_id), ("archive", agent_id)]


async def test_approved_delete_archives_the_former_exporters_text_for_tied_tasks(
    deletion_scenario: DeletionScenario, monkeypatch
):
    # Given an agent with tasks and logs whose timestamps tie, so many that the frozen history spans several pages, and
    # an approval whose accelerator will not run.
    scenario = deletion_scenario
    agent_id = await scenario.agent("owner")
    workspace = agent_manager._agent_dir(agent_id)
    workspace.mkdir()
    _ = await insert_history(scenario.db, agent_id=agent_id, created_by=scenario["owner"].id, tasks=3, logs=PAGED_LOGS)
    pages = record_pages(monkeypatch)
    exported = (await scenario.rows(REFERENCE_EXPORT, {"id": agent_id, "archived_at": PLACEHOLDER}))[0]["history"]
    request_id = str((await scenario.request("owner", agent_id)).json()["id"])
    monkeypatch.setattr(agent_stops, "schedule_background_task", lambda coroutine, **kwargs: coroutine.close())
    # When the genesis admin approves and a restarted worker consumes the outbox.
    assert (await scenario.approve("genesis", request_id)).status_code == 200
    await asyncio.gather(*tuple(background_tasks._tasks))
    pieces = await scenario.rows(
        "SELECT seq, body FROM agent_deletion_history WHERE agent_id = %(id)s ORDER BY seq", {"id": agent_id}
    )
    frozen = b"".join(HistoryPiece.from_row(row).body for row in pieces)
    assert len(pieces) > PAGE_PIECES
    await agent_deletion_cleanup.reconcile_deletion_cleanup()
    # Then the frozen pieces, and the archive made from them, are the former exporter's text to the byte.
    assert frozen == restamped(str(exported).encode(), frozen)
    archive = workspace.parent / "archive" / str(agent_id)
    assert (archive / "task_history.json").read_bytes() == frozen
    # And the archive was written reading the history page by page, down to the empty page.
    assert pages == walk_of(len(pieces))
    assert await scenario.rows("SELECT agent_id FROM agent_deletion_history") == []
