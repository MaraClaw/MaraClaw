"""Copies of the secrets of the company that an agent leaves, in what the engine itself keeps of the agent's files."""

from collections.abc import Generator, Iterable, Mapping
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Final
from uuid import UUID

from anyio import from_thread, to_thread

from app.config import get_settings
from app.core.json_types import json_loads_value
from app.core.logging import logger
from app.core.security import decrypt_data, encrypt_data
from app.dao import chat_upload_dao
from app.dao.agent_mcp_dao import agent_mcp_server_dao
from app.dao.document_ocr_job_dao import document_ocr_job_dao
from app.dao.workspace_dao import RevisionTexts, workspace_file_revision_dao
from app.records.agent_mcp import AgentMCPServerRecord
from app.services.guest_secret_copies import SecretCopies
from app.services.guest_secret_files import clean_folder
from app.services.guest_secret_objects import clean_stored_files, why_it_stays
from app.services.guest_secret_spellings import SpelledSecrets
from app.services.guest_secret_texts import clean_texts
from app.services.isolated_calls import IsolatedCalls
from app.services.storage_runtime.skill_journal import (
    SkillReplacementBlockedError,
    SkillReplacementBusyError,
    folder_guard,
    journal_dir,
)
from app.services.storage_runtime.skill_replacement import settle_skill_replacements
from app.services.workspace_collaboration import content_hash
from app.services.workspace_mirror import primary_store
from app.services.workspace_mirror_own_changes import expect_own_changes

_PAGE_ROWS: Final = 50
# Of the texts that are in memory at once, unless a single revision has more. What an agent writes has no limit.
_PAGE_BYTES: Final = 8 * 1024 * 1024


def _pages(sizes: Iterable[tuple[UUID, int]]) -> Generator[list[UUID]]:
    page: list[UUID] = []
    room = _PAGE_BYTES
    for revision_id, size in sizes:
        if page and (len(page) == _PAGE_ROWS or size > room):
            yield page
            page = []
            room = _PAGE_BYTES
        page.append(revision_id)
        room -= size
    if page:
        yield page


async def _without_copies(
    texts: Mapping[str, str], secrets: SpelledSecrets, calls: IsolatedCalls, *, what: str
) -> dict[str, str]:
    """Those of ``texts`` that had a copy in them, without it."""
    changed, left = await to_thread.run_sync(clean_texts, texts, secrets, calls)
    if left:
        logger.warning(
            "[CompanyTransfer] {} {} may have a copy of a secret left, since the search in each cost two processes: {}",
            len(left),
            what,
            left,
        )
    return changed


async def _clean_history(agent_id: UUID, secrets: SpelledSecrets, calls: IsolatedCalls) -> int:
    count = 0
    for ids in _pages(await workspace_file_revision_dao.text_sizes(agent_id)):
        revisions = await workspace_file_revision_dao.get_many(ids)
        texts = {
            f"{revision.id} {when}": text
            for revision in revisions
            for when, text in (("before", revision.before_content), ("after", revision.after_content))
            if text is not None
        }
        clean = await _without_copies(texts, secrets, calls, what=f"revisions of files of agent {agent_id}")
        changed: list[RevisionTexts] = []
        for revision in revisions:
            before, after = (clean.get(f"{revision.id} {when}") for when in ("before", "after"))
            if before is not None or after is not None:
                new_hash = content_hash(after or revision.after_content)
                changed.append(RevisionTexts(revision.id, before, after, new_hash))
        count += await workspace_file_revision_dao.replace_texts(changed)
    return count


async def _clean_scans(agent_id: UUID, secrets: SpelledSecrets, calls: IsolatedCalls) -> int:
    texts = await document_ocr_job_dao.checkpoint_texts(agent_id)
    clean = await _without_copies(
        {str(job_id): text for job_id, text in texts.items()}, secrets, calls, what=f"scans of agent {agent_id}"
    )
    return await document_ocr_job_dao.replace_checkpoint_texts({UUID(name): text for name, text in clean.items()})


def _definitions(servers: Iterable[AgentMCPServerRecord]) -> dict[str, str]:
    """The definitions of these servers by their names."""
    key = get_settings().SECRET_KEY
    found: dict[str, str] = {}
    for server in servers:
        if server.definition_ciphertext is None:
            continue
        try:
            found[server.name] = decrypt_data(server.definition_ciphertext, key)
        except ValueError:  # nobody else can read it either, and it must not keep the agent
            logger.warning(
                "[CompanyTransfer] leaving MCP server {} of agent {}: its stored definition cannot be read",
                server.name,
                server.agent_id,
            )
    return found


def _is_json(text: str) -> bool:
    try:
        _ = json_loads_value(text)
    except ValueError:
        return False
    return True


async def _clean_servers(agent_id: UUID, secrets: SpelledSecrets, calls: IsolatedCalls) -> int:
    servers = await agent_mcp_server_dao.list_for_agent(agent_id)
    definitions = await to_thread.run_sync(_definitions, servers)
    clean = await _without_copies(definitions, secrets, calls, what=f"MCP servers of agent {agent_id}")
    for name in [name for name, text in clean.items() if not _is_json(text)]:
        # What a guest named as a secret can be a part of an escape. The agent does not start with such a definition.
        logger.warning(
            "[CompanyTransfer] leaving a copy of a secret in MCP server {} of agent {}: nobody could read its"
            " definition without that",
            name,
            agent_id,
        )
        del clean[name]
    key = get_settings().SECRET_KEY
    return await agent_mcp_server_dao.replace_definitions(
        [
            replace(server, definition_ciphertext=encrypt_data(clean[server.name], key))
            for server in servers
            if server.name in clean
        ]
    )


async def clean_records(agent_id: UUID, secrets: SpelledSecrets, calls: IsolatedCalls) -> None:
    """Take the copies of ``secrets`` out of what PostgreSQL keeps of an agent's files.

    That is the history of the files, the texts of scans and uploads, and the definitions of its MCP servers, which go
    back into its config at its next start. Nobody but a purge may change these rows meanwhile, and the caller must not
    hold a connection, or it would be held while the texts are searched. A row without a copy is not written, so an
    attempt that failed can be made again from the start.
    """
    revisions = await _clean_history(agent_id, secrets, calls)
    scans = await _clean_scans(agent_id, secrets, calls)
    servers = await _clean_servers(agent_id, secrets, calls)
    uploads = await chat_upload_dao.forget_extracted(agent_id)
    if revisions or scans or servers or uploads:
        logger.info(
            "[CompanyTransfer] took the copies of a secret out of the records of agent {}: {} revisions of files, {}"
            " scans and {} MCP servers were changed, and {} uploads lost their text",
            agent_id,
            revisions,
            scans,
            servers,
            uploads,
        )


def _may_pass(error: Exception, *, is_patient: bool) -> bool:
    """Whether to wait for another attempt, which may settle the skill that this one could not.

    Nothing tells a full disk, which passes, from a folder that the guest has closed, so patience has an end.
    """
    if isinstance(error, SkillReplacementBusyError):
        return True
    return is_patient and not isinstance(error, SkillReplacementBlockedError) and why_it_stays(error) is None


async def _clean_journal(agent_dir: Path, folder: str, copies: SecretCopies, calls: IsolatedCalls) -> None:
    """Take the copies out of what the engine keeps to finish or undo the replacement of a skill."""
    whose = f"an unfinished skill of guest {agent_dir.name}"
    async with folder_guard(agent_dir, folder):
        await to_thread.run_sync(partial(clean_folder, journal_dir(agent_dir, folder), copies, calls, whose=whose))


def clean_elsewhere(
    agent_dir: Path, agent_id: UUID, copies: SecretCopies, calls: IsolatedCalls, *, is_patient: bool
) -> None:
    """Take the copies of a secret out of all that the engine keeps of an agent's files outside of ``agent_dir``.

    For a worker thread that an event loop has started: it blocks, and has that loop ask the store and PostgreSQL. The
    caller lets nobody else write a file of the agent meanwhile. Raises what another attempt can do without, and what is
    done by then is not done again. With ``is_patient`` that is also what keeps a skill from being settled for now.
    """
    # First, since it can put the old files of a skill back into the store, or new ones into the folder. And once a file
    # of a skill has changed, its journal can never be settled.
    unsettled = from_thread.run(
        partial(settle_skill_replacements, agent_dir, may_pass=partial(_may_pass, is_patient=is_patient))
    )
    store = primary_store()
    if store is not None:
        clean_stored_files(store, agent_id, copies, calls)
        from_thread.run(expect_own_changes, agent_id, agent_dir)
    from_thread.run(clean_records, agent_id, copies.spelled, calls)
    for folder in unsettled:  # last, so that it is kept as long as another attempt could still settle it
        from_thread.run(_clean_journal, agent_dir, folder, copies, calls)
