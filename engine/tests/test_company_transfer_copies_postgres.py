"""Copies of a company's keys in what PostgreSQL keeps of an agent's files (opt-in ``BOOTSTRAP_TEST_DATABASE_URL``)."""

import json
import re
import threading
from base64 import b64encode
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from itertools import chain
from typing import Final
from uuid import UUID, uuid4

import pytest

from app.config import get_settings
from app.core.domain.documents import DocumentScope
from app.core.json_types import JsonObject
from app.core.security import decrypt_data
from app.dao import chat_upload_dao
from app.dao.agent_dao import agent_dao
from app.dao.agent_mcp_dao import agent_mcp_server_dao
from app.dao.document_ocr_job_dao import document_ocr_job_dao
from app.dao.workspace_dao import workspace_file_revision_dao
from app.db.connection import Row
from app.db.session import get_connection
from app.records.agent_mcp import AgentMCPServerRecord
from app.records.document_ocr_job import (
    DocumentOcrAdmission,
    DocumentOcrCheckpoint,
    DocumentOcrCheckpointIdentity,
    NewDocumentOcrJob,
)
from app.records.workspace import WorkspaceFileRevisionRecord
from app.services import company_transfer_copies as copies
from app.services.agent_mcp_sync import desired_servers, encrypted_record
from app.services.company_transfer_copies import clean_records
from app.services.guest_secret_spellings import SpelledSecrets
from app.services.isolated_calls import IsolatedCalls, LostCallError
from app.services.workspace_collaboration import record_revision
from company_admission_fixtures import AdmissionScenario, admission_scenario
from guest_config_fakes import CallsInThisProcess
from im_token_cache_fakes import captured_app_log
from secret_copy_fakes import WRITTEN, hidden, make_key, rows
from test_gateway_lane_reads_postgres import dao_statements

__all__ = ["admission_scenario"]

KEY: Final = make_key("uuid")
PASSWORD: Final = make_key("password")[:7]
SECRETS: Final = SpelledSecrets([KEY], of_guest=[PASSWORD])


def _texts(key: str, password: str) -> dict[str, str]:
    """A file with a secret in it, for each of the ways to write one down."""
    written = {
        "as it is": WRITTEN["a variable"](key),
        "in base64": b64encode(key.encode()).decode(),
        "in two lines": "\n".join(rows(key, len(key) // 2)),
        "behind its name": f"DB_PASSWORD={password}",
    }
    return {way: f"Ghi chú:\n{text}\nHết.\n" for way, text in written.items()}


DIRTY: Final = _texts(KEY, PASSWORD)
CLEAN: Final = _texts(hidden(KEY), hidden(PASSWORD))
WITH_KEY: Final = DIRTY["as it is"]
WITHOUT_KEY: Final = CLEAN["as it is"]
HARMLESS: Final = "Ghi chú: nothing in here is a secret.\n"

# Each with the version of the row, which is another one as soon as somebody writes it.
_ROWS: Final[Mapping[str, str]] = {
    "revisions": (
        "SELECT r.xmin::text AS version, r.* FROM workspace_file_revisions r WHERE r.agent_id = %(agent)s "
        "ORDER BY r.created_at, r.id"
    ),
    "checkpoints": (
        "SELECT c.xmin::text AS version, c.* FROM document_ocr_checkpoints c WHERE c.agent_id = %(agent)s "
        "ORDER BY c.created_at, c.job_id"
    ),
    "uploads": (
        "SELECT u.xmin::text AS version, u.* FROM chat_uploads u WHERE u.agent_id = %(agent)s "
        "ORDER BY u.completed_at, u.upload_id"
    ),
    "servers": (
        "SELECT s.xmin::text AS version, s.* FROM agent_mcp_servers s WHERE s.agent_id = %(agent)s ORDER BY s.name"
    ),
}


@pytest.fixture(autouse=True)
def in_this_process(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(IsolatedCalls, "call", CallsInThisProcess.call)


async def _clean(agent_id: UUID) -> None:
    await clean_records(agent_id, SECRETS, IsolatedCalls())


async def _kept(scenario: AdmissionScenario, agent_id: UUID) -> dict[str, list[Row]]:
    """Every row of the agent in the four places."""
    return {place: await scenario.db.fetchall(query, {"agent": agent_id}) for place, query in _ROWS.items()}


def _hash(text: str) -> str:
    return sha256(text.encode()).hexdigest()


def _definition(note: str) -> JsonObject:
    return {"transport": "stdio", "command": "node", "args": ["server.js"], "env": {"NOTE": note, "PORT": 8080}}


async def _agent(scenario: AdmissionScenario) -> UUID:
    agent = await agent_dao.create(
        obj_in={"name": "Moving", "creator_id": scenario.applicant.id, "tenant_id": scenario.source_id}
    )
    return agent.id


async def _revise(
    agent_id: UUID, before: str | None, after: str | None, *, path: str = "notes.md", omitted: bool = False
) -> UUID:
    revision = await record_revision(
        agent_id=agent_id,
        path=path,
        operation="delete" if after is None else "write",
        actor_type="agent",
        actor_id=agent_id,
        before_content=before,
        after_content=after,
        content_omitted=omitted,
    )
    assert revision is not None
    return revision.id


async def _scan(agent_id: UUID, markdown: str) -> None:
    """Keep the text of a scan whose job has not ended."""
    name = str(uuid4())
    job = NewDocumentOcrJob(
        scope=DocumentScope.AGENT,
        agent_id=agent_id,
        tenant_id=None,
        storage_key=f"{agent_id}/{name}.pdf",
        sidecar_keys=(f"{agent_id}/{name}.md",),
        filename="scan.pdf",
        content_sha256=_hash(name),
        size_bytes=1,
    )
    assert await document_ocr_job_dao.enqueue(job) is DocumentOcrAdmission.ADMITTED
    # A day ahead, so that the job is due whatever the clock of the database says.
    claim = await document_ocr_job_dao.claim(
        lease_seconds=600, max_attempts=3, now=datetime.now(UTC) + timedelta(days=1)
    )
    assert claim is not None
    identity = DocumentOcrCheckpointIdentity.for_claim(claim, max_pages=2, model_options="any")
    assert await document_ocr_job_dao.save_checkpoint(claim, DocumentOcrCheckpoint(identity, markdown))


async def _upload(scenario: AdmissionScenario, agent_id: UUID, extracted: str) -> None:
    identity = chat_upload_dao.UploadIdentity(scenario.applicant.id, agent_id, uuid4())
    claim = await chat_upload_dao.claim(identity, "report.txt", _hash(extracted))
    assert isinstance(claim, chat_upload_dao.UploadClaim)
    await chat_upload_dao.reserve(claim.token, f"{identity.upload_id}.txt")
    await chat_upload_dao.published(claim.token, "1")
    await chat_upload_dao.complete(claim.token, extracted)


async def _serve(agent_id: UUID, name: str, note: str) -> None:
    await agent_mcp_server_dao.save(encrypted_record(agent_id, name, _definition(note)))


async def _fill(scenario: AdmissionScenario, agent_id: UUID, text: str) -> None:
    """Give the agent one row with ``text`` in each of the four places."""
    _ = await _revise(agent_id, text, f"{text}More.\n")
    await _scan(agent_id, text)
    await _upload(scenario, agent_id, text)
    await _serve(agent_id, "own", text)


@pytest.mark.parametrize("way", DIRTY)
async def test_a_copy_of_a_secret_is_replaced_in_each_place_and_nothing_else_changes(
    admission_scenario: AdmissionScenario, way: str
) -> None:
    # Given an agent with a secret in its history, a scan, an upload and the definition of an MCP server.
    agent_id = await _agent(admission_scenario)
    await _fill(admission_scenario, agent_id, DIRTY[way])
    before = await _kept(admission_scenario, agent_id)
    # When its records are cleaned.
    await _clean(agent_id)
    # Then other letters stand in place of those of the secret, and the hash of a revision fits to its new text.
    clean = CLEAN[way]
    after = await _kept(admission_scenario, agent_id)
    changes = {
        "revisions": {
            "before_content": clean,
            "after_content": f"{clean}More.\n",
            "content_hash": _hash(f"{clean}More.\n"),
        },
        "checkpoints": {"markdown": clean},
        "uploads": {"extracted": None},
        "servers": {"definition_ciphertext": after["servers"][0]["definition_ciphertext"]},
    }
    assert await desired_servers(agent_id) == {"own": _definition(clean)}
    # And every other column of the rows is as before, the times of the last change included.
    assert after == {
        place: [{**before[place][0], **changes[place], "version": after[place][0]["version"]}] for place in _ROWS
    }


async def test_the_rows_of_another_agent_stay_as_they_are(admission_scenario: AdmissionScenario) -> None:
    # Given two agents of a company with the same texts.
    moving, staying = [await _agent(admission_scenario) for _ in range(2)]
    for agent_id in (moving, staying):
        await _fill(admission_scenario, agent_id, WITH_KEY)
    before = await _kept(admission_scenario, staying)
    # When the records of one of them are cleaned.
    await _clean(moving)
    # Then those of the other one were not even written.
    assert await _kept(admission_scenario, staying) == before
    assert KEY not in str(await _kept(admission_scenario, moving))


@pytest.mark.parametrize(
    "long", [{}, {3: 40_000, 4: 40_000, 60: 40_000, 80: 40_000, 90: 100_000}], ids=["short ones", "some long ones"]
)
async def test_a_long_history_is_cleaned_in_pages_of_few_rows_and_few_bytes(
    admission_scenario: AdmissionScenario, monkeypatch: pytest.MonkeyPatch, long: Mapping[int, int]
) -> None:
    # Given more revisions than two pages have, all of them short, or some long and one longer than a page may be.
    limit = 64 * 1024
    monkeypatch.setattr(copies, "_PAGE_BYTES", limit)
    agent_id = await _agent(admission_scenario)
    ends = {f"{n}.md": f"{n}\n{'-' * long.get(n, 0)}" for n in range(107)}
    sizes = {
        await _revise(agent_id, None, WITH_KEY + end, path=path): len((WITH_KEY + end).encode())
        for path, end in ends.items()
    }
    pages: list[list[UUID]] = []
    get_many = workspace_file_revision_dao.get_many

    async def recorded(ids: Sequence[UUID]) -> list[WorkspaceFileRevisionRecord]:
        pages.append([*ids])
        return await get_many(ids)

    monkeypatch.setattr(workspace_file_revision_dao, "get_many", recorded)
    # When they are cleaned.
    await _clean(agent_id)
    # Then each of them is clean.
    after = (await _kept(admission_scenario, agent_id))["revisions"]
    assert {row["path"]: row["after_content"] for row in after} == {
        path: WITHOUT_KEY + end for path, end in ends.items()
    }
    # And each was read once, never too many or too much at a time, and not one by one either.
    assert sorted(chain.from_iterable(pages)) == sorted(sizes)
    assert all(len(page) == 1 or (len(page) <= 50 and sum(map(sizes.__getitem__, page)) <= limit) for page in pages)
    assert len(pages) < 15


async def test_a_revision_without_one_of_its_texts_is_cleaned_in_the_other(
    admission_scenario: AdmissionScenario,
) -> None:
    # Given a deleted file, one from which the user took the key, a new one, one that was empty before, and one of
    # which no text was kept.
    agent_id = await _agent(admission_scenario)
    _ = await _revise(agent_id, WITH_KEY, None)
    _ = await _revise(agent_id, WITH_KEY, HARMLESS)
    _ = await _revise(agent_id, None, WITH_KEY)
    _ = await _revise(agent_id, "", WITH_KEY)
    _ = await _revise(agent_id, None, None, omitted=True)
    before = (await _kept(admission_scenario, agent_id))["revisions"]
    # When the records of the agent are cleaned.
    await _clean(agent_id)
    # Then the text that is there has no key, one that is not there is still not there, and the hash fits.
    after = (await _kept(admission_scenario, agent_id))["revisions"]
    assert [(row["before_content"], row["after_content"], row["content_hash"]) for row in after] == [
        (WITHOUT_KEY, None, _hash("")),
        (WITHOUT_KEY, HARMLESS, _hash(HARMLESS)),
        (None, WITHOUT_KEY, _hash(WITHOUT_KEY)),
        ("", WITHOUT_KEY, _hash(WITHOUT_KEY)),
        (None, None, _hash("")),
    ]
    # And the one without a text was not written.
    assert after[-1] == before[-1]


async def test_a_row_without_a_copy_is_not_written(admission_scenario: AdmissionScenario) -> None:
    # Given a row without a secret and one with a key, in each place where a text is kept.
    agent_id = await _agent(admission_scenario)
    for name, text in (("a", HARMLESS), ("b", WITH_KEY)):
        _ = await _revise(agent_id, None, text)
        await _scan(agent_id, text)
        await _serve(agent_id, name, text)
    before = await _kept(admission_scenario, agent_id)
    # When they are cleaned.
    await _clean(agent_id)
    # Then only the second one of each has another version.
    after = await _kept(admission_scenario, agent_id)
    for place in ("revisions", "checkpoints", "servers"):
        assert [new["version"] == old["version"] for new, old in zip(after[place], before[place], strict=True)] == [
            True,
            False,
        ], place


async def test_a_definition_that_cannot_be_read_stays_and_is_named_in_the_log(
    admission_scenario: AdmissionScenario,
) -> None:
    # Given a server that was removed, one of which a part of the definition is lost, and one behind them.
    agent_id = await _agent(admission_scenario)
    await agent_mcp_server_dao.save(encrypted_record(agent_id, "a-removed", None))
    whole = encrypted_record(agent_id, "b-broken", _definition(WITH_KEY)).definition_ciphertext
    assert whole is not None
    await agent_mcp_server_dao.save(AgentMCPServerRecord(agent_id, "b-broken", whole[:-8]))
    await _serve(agent_id, "c-working", WITH_KEY)
    before = (await _kept(admission_scenario, agent_id))["servers"]
    # When the records of the agent are cleaned.
    with captured_app_log() as lines:
        await _clean(agent_id)
    # Then the first two are as before, and the last one is clean.
    after = (await _kept(admission_scenario, agent_id))["servers"]
    assert after[:2] == before[:2]
    working = decrypt_data(str(after[2]["definition_ciphertext"]), get_settings().SECRET_KEY)
    assert json.loads(working) == _definition(WITHOUT_KEY)
    # And only the broken one is named in a warning, without anything of its definition.
    [warning] = [line for line in lines if "WARNING" in line]
    assert "b-broken" in warning
    assert str(agent_id) in warning
    assert not any(other in "".join(lines) for other in ("a-removed", "c-working", KEY, whole[:20]))


@pytest.mark.parametrize(
    ("password", "note"),
    [("1ebf", "PASSWORD=\u1ebf!"), ("nabcd1234", "password:\nabcd1234"), ("u1ea1\\u1ebfp", "/data/T\u1ea1\u1ebfp")],
    ids=["in an escape", "from an escape on", "over two escapes"],
)
async def test_a_definition_that_nobody_could_read_any_more_stays_and_is_named_in_the_log(
    admission_scenario: AdmissionScenario, password: str, note: str
) -> None:
    # Given a server with a text that JSON writes with an escape, and a word of the guest that has a part of that.
    agent_id = await _agent(admission_scenario)
    await _serve(agent_id, "a-server", note)
    await _serve(agent_id, "b-server", f"password: {password}")
    # When the records of the agent are cleaned.
    with captured_app_log() as lines:
        await clean_records(agent_id, SpelledSecrets(of_guest=[password]), IsolatedCalls())
    # Then the engine can still start the agent, with the first server as it was and the second one without the word.
    servers = await desired_servers(agent_id)
    assert servers == {"a-server": _definition(note), "b-server": _definition(f"password: {hidden(password)}")}
    # And the log names the first one.
    [warning] = [line for line in lines if "WARNING" in line]
    assert "a-server" in warning
    assert str(agent_id) in warning


async def test_a_text_that_costs_two_processes_stays_and_is_named_in_the_log(
    admission_scenario: AdmissionScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given two rows with a key in each place where a text is kept, and the search in one of them costs the process.
    agent_id = await _agent(admission_scenario)
    for name, text in (("a", f"{WITH_KEY}and too much"), ("b", WITH_KEY)):
        _ = await _revise(agent_id, text, HARMLESS + name)
        await _scan(agent_id, text)
        await _serve(agent_id, name, text)
    before = await _kept(admission_scenario, agent_id)
    call = CallsInThisProcess.call

    def dying[**P, T](
        self: CallsInThisProcess, seconds: float, function: Callable[P, T], *args: P.args, **kwargs: P.kwargs
    ) -> T:
        if "too much" in str(args):
            raise LostCallError("its process ended with -9")
        return call(self, seconds, function, *args, **kwargs)

    monkeypatch.setattr(IsolatedCalls, "call", dying)
    # When they are cleaned.
    with captured_app_log() as lines:
        await _clean(agent_id)
    # Then that one is as before and the other has no key.
    after = await _kept(admission_scenario, agent_id)
    for place in ("revisions", "checkpoints", "servers"):
        stays, changes = zip(before[place], after[place], strict=True)
        assert stays[0] == stays[1], place
        assert changes[0] != changes[1], place
        assert KEY not in str(changes[1]), place
    # And a warning for each place says which one that is, but nothing of its text.
    warnings = [line for line in lines if "WARNING" in line]
    names = (before["revisions"][0]["id"], before["checkpoints"][0]["job_id"], "'a'")
    assert [str(name) in line for name, line in zip(names, warnings, strict=True)] == [True] * 3
    assert KEY not in "".join(lines)


async def test_a_second_run_changes_nothing_and_the_log_only_counts(admission_scenario: AdmissionScenario) -> None:
    # Given four revisions, three scans, two uploads and a server with a key.
    agent_id = await _agent(admission_scenario)
    await _fill(admission_scenario, agent_id, WITH_KEY)
    for _ in range(3):
        _ = await _revise(agent_id, None, WITH_KEY)
    for _ in range(2):
        await _scan(agent_id, WITH_KEY)
    await _upload(admission_scenario, agent_id, WITH_KEY)
    # When they are cleaned.
    with captured_app_log() as lines:
        await _clean(agent_id)
    # Then one line of the log has these numbers behind the agent, and nothing of a text.
    [line] = [line for line in lines if "[CompanyTransfer]" in line]
    assert sorted(map(int, re.findall(r"\d+", line.partition(str(agent_id))[2]))) == [1, 2, 3, 4]
    assert not any(secret in "".join(lines) for secret in (KEY, hidden(KEY)))
    # And when it is done again, no row is written, and there is nothing to say.
    after = await _kept(admission_scenario, agent_id)
    assert KEY not in str(after)
    with captured_app_log() as lines:
        await _clean(agent_id)
    assert await _kept(admission_scenario, agent_id) == after
    assert not any("[CompanyTransfer]" in line for line in lines)


async def test_a_revision_that_is_purged_meanwhile_is_no_error(
    admission_scenario: AdmissionScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given three revisions, of which the purge takes one before its page is read, and one before it is written.
    agent_id = await _agent(admission_scenario)
    first, second, third = [await _revise(agent_id, None, WITH_KEY) for _ in range(3)]
    get_many = workspace_file_revision_dao.get_many

    async def purged(ids: Sequence[UUID]) -> list[WorkspaceFileRevisionRecord]:
        _ = await workspace_file_revision_dao.delete(record_id=first)
        page = await get_many(ids)
        _ = await workspace_file_revision_dao.delete(record_id=second)
        return page

    monkeypatch.setattr(workspace_file_revision_dao, "get_many", purged)
    # When they are cleaned.
    await _clean(agent_id)
    # Then the last one is clean, and the others are still gone.
    after = (await _kept(admission_scenario, agent_id))["revisions"]
    assert [(row["id"], row["after_content"]) for row in after] == [(third, WITHOUT_KEY)]


async def test_no_connection_is_held_while_a_thread_looks_for_copies(
    admission_scenario: AdmissionScenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Given an agent with a key in each place, and a look at where the copies are looked for.
    agent_id = await _agent(admission_scenario)
    await _fill(admission_scenario, agent_id, WITH_KEY)
    masked = SpelledSecrets.masked
    seen: list[tuple[bool, bool]] = []

    def watched(secrets: SpelledSecrets, data: bytes) -> bytes:
        seen.append((get_connection() is None, threading.current_thread() is not threading.main_thread()))
        return masked(secrets, data)

    monkeypatch.setattr(SpelledSecrets, "masked", watched)
    # When its records are cleaned.
    await _clean(agent_id)
    # Then the two texts of the revision, the scan and the definition were each looked at beside the event loop, and
    # with no connection.
    assert seen == [(True, True)] * 4


async def test_every_statement_finds_its_rows_by_an_index(admission_scenario: AdmissionScenario) -> None:
    # Given an agent with a key in each place, and the statements that take the copies out.
    agent_id = await _agent(admission_scenario)
    await _fill(admission_scenario, agent_id, WITH_KEY)
    _, statements = await dao_statements(lambda: _clean(agent_id))
    # When the planner is asked about each of them. The tables are so small that it would read them as a whole if it
    # might, so a plan that does not has an index that serves it.
    await admission_scenario.db.execute("SET enable_seqscan = off")
    plans = [
        "\n".join(
            str(row["QUERY PLAN"])
            for row in await admission_scenario.db.fetchall(f"EXPLAIN (COSTS OFF) {query}", params)
        )
        for query, params in statements
    ]
    # Then none of them reads a whole table.
    assert not [plan for plan in plans if "Seq Scan" in plan]
    # And the history is found by the agent once, and then read and written by the ids.
    ids, page, written = [plan for plan in plans if "workspace_file_revisions" in plan]
    assert "Index Cond: (agent_id = " in ids
    assert "workspace_file_revisions_pkey" in page
    assert "workspace_file_revisions_pkey" in written
