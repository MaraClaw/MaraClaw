"""Replace one skill folder so that an engine that stops anywhere in the work can finish or undo it on restart.

Nothing changes before the journal (`skill_journal`) holds the plan, the bytes of everything the plan destroys and the
bytes of everything it writes. Each change in storage is then one conditional call against the version seen while
backing up, announced in the journal before it is sent and recorded with the storage version it produced once it
returned. The folder is published last, by moving the staged copy into the guest's tree after checking that the guest's
folder is still the one the plan saw (there is nothing to move when storage is that tree).

Storage is one store. Behind a ``FallbackStorageBackend``, whose fallback is the guest's own tree, it is the primary
alone (`_journaled_store`): through the wrapper a conditional delete would remove the guest's copy, a create would
refuse a path only the guest holds and a read would promote it, so the guest's files would change a step at a time
instead of by the one swap that is checked.

A replacement that fails, or whose process stops, is settled from the journal by what storage holds now, never by what
the engine remembers. An object is the engine's own only while it holds the version the journal recorded for its write:
the same bytes prove nothing, since an editor can save them too. Its own objects are put back by a conditional write
on the version found. An object holding the planned result without such a record (the stop came after the request
returned and before its record) is left untouched and the replacement is finished around it. Anything else, an object
edited, deleted or created since, is never overwritten: it keeps the folder unpublished, and the journal keeps the
evidence for a person.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from functools import partial
from pathlib import Path, PurePosixPath
from uuid import UUID

import anyio

from app.core.logging import logger
from app.services.agent_context_cache import invalidate_for_workspace_paths
from app.services.skill_provider import MAX_SKILL_SIZE
from app.services.storage_runtime.agent_files import agent_storage_key
from app.services.storage_runtime.base import (
    ConditionalWriteResult,
    StorageBackend,
    StorageReadChangedError,
    StorageReadLimitExceededError,
    StorageSnapshot,
    WriteCondition,
    content_hash_bytes,
)
from app.services.storage_runtime.facade import get_storage_backend, guess_content_type
from app.services.storage_runtime.fallback import FallbackStorageBackend
from app.services.storage_runtime.local import LocalStorageBackend
from app.services.storage_runtime.skill_journal import (
    Conflict,
    Journal,
    Plan,
    Previous,
    SkillFilesConflictError,
    SkillReplacementBlockedError,
    Step,
    Version,
    folder_guard,
    journaled_folders,
)
from app.services.storage_runtime.skill_local import check, fingerprint, publish, put_back


class State(StrEnum):
    UNTOUCHED = "untouched"  # never sent, or refused by storage: nothing of the engine's is there
    OLD = "old"  # holds what the plan found there
    OURS = "ours"  # holds the version the journal recorded for the engine's write, or the removal it confirmed
    UNPROVEN = "unproven"  # holds the planned result, but no record says the engine put it there
    FOREIGN = "foreign"  # holds anything else


@dataclass(frozen=True, slots=True)
class Found:
    """What storage holds at a key: the digest and version of the object, never its bytes."""

    sha256: str
    token: str


@dataclass(frozen=True, slots=True)
class Seen:
    number: int
    step: Step
    state: State
    found: Found | None = None
    reason: str = ""


async def _stored_files(storage: StorageBackend, prefix: str) -> list[str]:
    """The keys of every file below `prefix`, one folder listing at a time."""
    keys: list[str] = []
    pending = [prefix]
    while pending:
        for entry in await storage.list_dir(pending.pop()):
            if entry.is_dir:
                pending.append(entry.key)
            else:
                keys.append(entry.key)
    return sorted(keys)


async def _snapshot(storage: StorageBackend, key: str, rel: str) -> StorageSnapshot | None:
    """The bytes and version at `key`, or None when nothing is there; a folder or a file too big to keep conflicts."""
    try:
        return await storage.read_snapshot_bounded(key, MAX_SKILL_SIZE)
    except StorageReadLimitExceededError:
        raise SkillFilesConflictError(f"{rel} is larger than a skill file may be") from None
    except StorageReadChangedError:
        raise SkillFilesConflictError(f"{rel} changed while it was being read") from None
    except FileNotFoundError:
        if await storage.is_dir(key):
            raise SkillFilesConflictError(f"{rel} is a folder") from None
        return None


async def _found(storage: StorageBackend, key: str, rel: str) -> Found | None:
    """The digest and version of the object at `key`, None when nothing is there; its bytes are not kept.

    A skill can hold many files, so recovery reads them one at a time and lets each go once it is described.
    """
    snapshot = await _snapshot(storage, key, rel)
    return None if snapshot is None else Found(snapshot.sha256, snapshot.version.token)


async def _arm(
    storage: StorageBackend, journal: Journal, agent_id: UUID, skill_dir: Path, files: dict[str, bytes]
) -> Plan:
    """Write the journal: the bytes of every object the replacement changes, the staged folder, then the plan.

    Objects are read one at a time and never kept in memory; the new folder is the only set of bytes held whole.
    """
    prefix = agent_storage_key(agent_id, f"skills/{skill_dir.name}")
    shared = isinstance(storage, LocalStorageBackend) and (
        await anyio.Path(storage.root / prefix).resolve() == await anyio.Path(skill_dir).resolve()
    )
    await anyio.to_thread.run_sync(journal.reset)
    replaced: dict[str, Previous] = {}
    unchanged: set[str] = set()
    for key in await _stored_files(storage, prefix):
        rel = key.removeprefix(f"{prefix}/")
        snapshot = await _snapshot(storage, key, rel)
        if snapshot is None:
            continue
        if rel in files and content_hash_bytes(files[rel]) == snapshot.sha256:
            unchanged.add(rel)
            continue
        number = len(replaced)
        await anyio.to_thread.run_sync(journal.keep, number, snapshot.data)
        replaced[rel] = Previous(
            sha256=snapshot.sha256, size=len(snapshot.data), token=snapshot.version.token, backup=number
        )
    steps = [
        Step(rel=rel, old=replaced.get(rel), new=Version(sha256=content_hash_bytes(data), size=len(data)))
        for rel, data in files.items()
        if rel not in unchanged
    ]
    steps += [Step(rel=rel, old=old) for rel, old in sorted(replaced.items()) if rel not in files]
    local = None if shared else await anyio.to_thread.run_sync(fingerprint, journal.agent_dir, skill_dir)
    await anyio.to_thread.run_sync(journal.stage, files)
    plan = Plan(agent_id=agent_id, folder=skill_dir.name, prefix=prefix, shared=shared, local=local, steps=steps)
    await anyio.to_thread.run_sync(journal.arm, plan)
    return plan


async def _change(storage: StorageBackend, journal: Journal, prefix: str, step: Step) -> ConditionalWriteResult:
    """Send one step as a single conditional call: on the version backed up, or on the key being absent."""
    key = f"{prefix}/{step.rel}"
    old, new = step.old, step.new
    if new is None:
        if old is None:
            raise ValueError(f"The plan has no change for {step.rel}")
        return await storage.delete_if_match(key, condition=WriteCondition(version_token=old.token))
    data = await anyio.to_thread.run_sync(journal.staged_bytes, step.rel)
    if content_hash_bytes(data) != new.sha256:
        raise SkillFilesConflictError(f"The staged copy of {step.rel} changed after the plan was armed")
    content_type = guess_content_type(step.rel)
    if old is None:
        return await storage.create_bytes_if_absent(key, data, content_type=content_type)
    condition = WriteCondition(version_token=old.token)
    return await storage.write_bytes_if_match(key, data, condition=condition, content_type=content_type)


def _proof(result: ConditionalWriteResult, step: Step) -> str:
    """The storage version the write produced, the one thing a restart can tell the engine's object by; '' if unnamed."""
    version, new = result.current_version, step.new
    if new is None or version is None or not version.exists:
        return ""
    return version.token


async def _apply(
    storage: StorageBackend, journal: Journal, plan: Plan, satisfied: frozenset[int] = frozenset()
) -> None:
    """Send the steps in order, each announced first and recorded after; a step storage refuses ends the work."""
    for number, step in enumerate(plan.steps):
        if number in satisfied:
            continue
        await anyio.to_thread.run_sync(journal.start, number)
        result = await _change(storage, journal, plan.prefix, step)
        if result.ok:
            await anyio.to_thread.run_sync(partial(journal.finish, number, _proof(result, step)))
            continue
        await anyio.to_thread.run_sync(journal.refuse, number)
        if step.new is not None or not result.key_gone:  # a removal of what is already gone is done
            raise SkillFilesConflictError(f"Skill file changed during install: {step.rel}")


def _classify(step: Step, found: Found | None, finished: str | None) -> tuple[State, str]:
    """Whose hands an object is in. Only the version a finished step recorded proves the engine wrote it; bytes never do."""
    old, new, rel = step.old, step.new, step.rel
    if found is None:
        if new is None:  # a removal: absent is the result, and only a returned call confirms it was the engine's
            return (
                (State.OURS, "")
                if finished is not None
                else (State.UNPROVEN, f"{rel} is gone, but nothing proves the replacement removed it")
            )
        if old is None:  # a creation that is not there: as before
            return State.OLD, ""
        return State.FOREIGN, f"{rel} was deleted after the replacement began to rewrite it"
    token, digest = found.token, found.sha256
    # The backend's content_hash may be an opaque ETag. Compare the actual snapshot's SHA-256 instead.
    if new is not None and bool(finished) and token == finished and digest == new.sha256:
        return State.OURS, ""
    if old is not None and (token == old.token or digest == old.sha256):
        return State.OLD, ""
    if new is not None and digest == new.sha256:
        return State.UNPROVEN, f"{rel} holds the new bytes, but nothing proves the replacement wrote them"
    return State.FOREIGN, f"{rel} was changed by someone else"


async def _observe(storage: StorageBackend, plan: Plan, marks_of: Journal) -> list[Seen]:
    """Read every step the engine may have sent and say whose hands its object is in."""
    marks = await anyio.to_thread.run_sync(marks_of.marks)
    seen: list[Seen] = []
    for number, step in enumerate(plan.steps):
        if number not in marks.started or number in marks.refused:
            seen.append(Seen(number, step, State.UNTOUCHED))
            continue
        try:
            found = await _found(storage, f"{plan.prefix}/{step.rel}", step.rel)
        except SkillFilesConflictError as unreadable:
            seen.append(Seen(number, step, State.FOREIGN, reason=str(unreadable)))
            continue
        state, reason = _classify(step, found, marks.finished.get(number))
        seen.append(Seen(number, step, state, found, reason))
    return seen


async def _kept(journal: Journal, rel: str, old: Previous) -> bytes:
    data = await anyio.to_thread.run_sync(journal.kept, old.backup)
    if content_hash_bytes(data) != old.sha256:
        raise SkillFilesConflictError(f"The backup of {rel} is damaged")
    return data


async def _undo(storage: StorageBackend, journal: Journal, plan: Plan, item: Seen) -> str | None:
    """Put one of the engine's own objects back as it was, only while it is still the version it wrote.

    None when it is back; otherwise why it was left alone.
    """
    rel, old, found = item.step.rel, item.step.old, item.found
    key, content_type = f"{plan.prefix}/{rel}", guess_content_type(rel)
    try:
        if old is None:  # a creation: remove the very version it made
            if found is None:
                return None
            result = await storage.delete_if_match(key, condition=WriteCondition(version_token=found.token))
            return None if result.ok or result.key_gone else f"{rel} changed while it was being removed"
        data = await _kept(journal, rel, old)
        if found is None:  # a removal: bring the file back unless something took its place
            result = await storage.create_bytes_if_absent(key, data, content_type=content_type)
            return None if result.ok else f"{rel} was created again before it could be put back"
        condition = WriteCondition(version_token=found.token)  # a rewrite: the old bytes over that version
        result = await storage.write_bytes_if_match(key, data, condition=condition, content_type=content_type)
        return None if result.ok else f"{rel} changed while it was being put back"
    except SkillFilesConflictError as damaged:
        return str(damaged)


def _conflict(item: Seen, reason: str) -> Conflict:
    step = item.step
    return Conflict(
        rel=step.rel,
        reason=reason,
        found=None if item.found is None else item.found.sha256,
        old=None if step.old is None else step.old.sha256,
        new=None if step.new is None else step.new.sha256,
    )


async def _roll_back(
    storage: StorageBackend, journal: Journal, plan: Plan, skill_dir: Path, seen: list[Seen]
) -> list[Conflict]:
    """Undo what the engine provably did, newest step first, then give the guest its old folder back.

    Objects not proven to be the engine's own are left exactly as found and reported with the rest of what is in doubt.
    """
    conflicts: list[Conflict] = []
    for item in reversed(seen):
        if item.state is State.OURS:
            reason = await _undo(storage, journal, plan, item)
        elif item.state in {State.UNPROVEN, State.FOREIGN}:
            reason = item.reason
        else:
            continue
        if reason is not None:
            conflicts.append(_conflict(item, reason))
    if not plan.shared:
        reason = await anyio.to_thread.run_sync(put_back, skill_dir, journal)
        if reason is not None:
            conflicts.append(Conflict(rel=f"skills/{plan.folder}", reason=reason))
    return conflicts


async def _complete(storage: StorageBackend, journal: Journal, plan: Plan, skill_dir: Path, seen: list[Seen]) -> None:
    """Finish the work around the objects nothing proves are the engine's own: send the rest, publish, commit.

    The guest's folder is checked before storage is touched, so an edit made there while the engine was away stops the
    work before it changes anything. `SkillFilesConflictError` when storage refuses a step or the guest's folder changed.
    """
    if not plan.shared:
        await anyio.to_thread.run_sync(partial(check, skill_dir, journal, plan.local))
    satisfied = frozenset(item.number for item in seen if item.state in {State.OURS, State.UNPROVEN})
    await _apply(storage, journal, plan, satisfied)
    if not plan.shared:
        await anyio.to_thread.run_sync(partial(publish, skill_dir, journal, plan.local))
    await anyio.to_thread.run_sync(journal.commit)


async def _resolve(storage: StorageBackend, journal: Journal, plan: Plan, skill_dir: Path, *, recovering: bool) -> bool:
    """Finish a replacement that is safe to finish, otherwise undo it; True when it ended published.

    Only a restart finishes (a live failure always undoes), and only when nothing was refused and nothing is foreign.
    `SkillReplacementBlockedError` when something it must not overwrite keeps the folder unpublished.
    """
    seen = await _observe(storage, plan, journal)
    states = {item.state for item in seen}
    refused = bool((await anyio.to_thread.run_sync(journal.marks)).refused)
    conflicts: list[Conflict] = []
    if recovering and not refused and State.UNPROVEN in states and State.FOREIGN not in states:
        try:
            await _complete(storage, journal, plan, skill_dir, seen)
        except SkillFilesConflictError as unfinished:
            logger.warning(f"Skill {plan.folder} of agent {plan.agent_id} could not be finished: {unfinished}")
            conflicts.append(Conflict(rel=f"skills/{plan.folder}", reason=f"it could not be finished: {unfinished}"))
            seen = await _observe(storage, plan, journal)
        else:
            return True
    conflicts += await _roll_back(storage, journal, plan, skill_dir, seen)
    if conflicts:
        await anyio.to_thread.run_sync(journal.block, conflicts)
        raise SkillReplacementBlockedError(
            f"Skill {plan.folder!r} stays unpublished until this is settled: "
            f"{'; '.join(conflict.reason for conflict in conflicts)} (the evidence is in {journal.root})"
        )
    return False


async def _finalize(storage: StorageBackend, journal: Journal, plan: Plan) -> None:
    """The outcome is certain: tell the skills context, tidy the folders the replacement emptied, release the journal."""
    await invalidate_for_workspace_paths(plan.agent_id, f"skills/{plan.folder}")
    parents = {parent for step in plan.steps for parent in PurePosixPath(step.rel).parents if parent.parts}
    for parent in sorted(parents, key=lambda folder: -len(folder.parts)):
        try:
            await storage.remove_empty_directory(f"{plan.prefix}/{parent}")
        except Exception as error:
            logger.warning(f"Skill replacement left folder {plan.prefix}/{parent}: {type(error).__name__}: {error}")
    await anyio.to_thread.run_sync(journal.discard)


async def _settle(storage: StorageBackend, agent_dir: Path, folder: str) -> None:
    """Finish the replacement of one folder that an earlier process left, or undo it; the caller holds the guard."""
    journal = Journal(agent_dir, folder)
    try:
        plan = await anyio.to_thread.run_sync(journal.read_plan)
        if plan is None:
            await anyio.to_thread.run_sync(journal.discard)  # it never armed, or was being deleted
            return
        published = await anyio.to_thread.run_sync(partial(journal.published, shared=plan.shared))
        if not published:
            published = await _resolve(storage, journal, plan, agent_dir / "skills" / folder, recovering=True)
    except ValueError as unreadable:
        raise SkillReplacementBlockedError(
            f"The journal of skill {folder!r} cannot be read ({journal.root}): {unreadable}"
        ) from unreadable
    await _finalize(storage, journal, plan)
    logger.info(f"Settled an interrupted skill replacement of agent {plan.agent_id}: published={published}")


def _journaled_store(storage: StorageBackend) -> StorageBackend:
    """The store a replacement and its settlement address: behind a legacy fallback, the primary alone.

    A start, a mirror pass and an install all resolve it here, so none of them reaches the guest's tree through the
    wrapper. What only the guest's folder holds goes with the folder, to the journal, and returns with a rollback.
    """
    return storage.primary if isinstance(storage, FallbackStorageBackend) else storage


async def settle_skill_replacements(
    agent_dir: Path, storage: StorageBackend | None = None, *, may_pass: Callable[[Exception], bool] | None = None
) -> frozenset[str]:
    """Finish or undo every replacement of one agent's skills that an earlier process left; the folders still unsettled.

    The caller holds its own locks (a start, the guest-write section and the mirror lock), so this takes only each
    folder's guard, without waiting. A folder stays unsettled while another process holds that guard, or while an object
    in it was changed after the stop and must not be overwritten; nothing may publish or consume it meanwhile.

    An error that ``may_pass``, as the caller sees it, is raised instead of leaving the folder unsettled.
    """
    unsettled: set[str] = set()
    for folder in await anyio.to_thread.run_sync(journaled_folders, agent_dir):
        try:
            async with folder_guard(agent_dir, folder):
                store = _journaled_store(get_storage_backend() if storage is None else storage)
                await _settle(store, agent_dir, folder)
        except Exception as error:
            if may_pass is not None and may_pass(error):
                raise
            logger.warning(
                f"Skill {folder} of agent {agent_dir.name} "
                + (
                    f"stays unpublished: {error}"
                    if isinstance(error, SkillReplacementBlockedError)
                    else f"could not be settled: {type(error).__name__}: {error}"
                )
            )
            unsettled.add(folder)
    return frozenset(unsettled)


async def _undo_live(
    storage: StorageBackend, journal: Journal, plan: Plan, skill_dir: Path, failure: BaseException
) -> None:
    """Undo a replacement that failed in this process; the caller then raises `failure` unless this raises first.

    A failure that is not an `Exception` (cancellation, a stop) always propagates as itself.
    """
    try:
        _ = await _resolve(storage, journal, plan, skill_dir, recovering=False)
        await _finalize(storage, journal, plan)
    except SkillReplacementBlockedError as blocked:
        if isinstance(failure, Exception):
            raise blocked from failure
    except Exception as repair_error:
        if not isinstance(failure, Exception):
            logger.error(
                f"Skill replacement repair failed while stopping: {type(repair_error).__name__}: {repair_error}"
            )
            return
        raise BaseExceptionGroup("Skill replacement and its repair failed", [failure, repair_error]) from None


async def replace_skill_folder(
    storage: StorageBackend, agent_id: UUID, skill_dir: Path, files: dict[str, bytes], *, agent_dir: Path | None = None
) -> None:
    """Replace the skill folder in storage and in the guest's tree with `files`, all or nothing, recoverably.

    An earlier replacement of the folder is settled first. Any failure, cancellation included, undoes this one unless
    the folder was already published; a stop of the process leaves the journal for the next start. Returns only once
    the new folder is published and the skills context is invalidated. `SkillReplacementBlockedError` means the folder
    is held or unsettled; `SkillFilesConflictError` that storage or the guest held something this replacement must not
    overwrite, and nothing of it stays.

    `agent_dir` is the agent's directory on this host; it defaults to the skill folder's grandparent, so a caller that
    resolved `skills` through a link names it. Behind a legacy fallback `storage` is its primary alone.
    """
    if await anyio.Path(skill_dir).is_symlink():
        raise ValueError("Skill destination must not be a symlink")
    storage = _journaled_store(storage)
    owner = agent_dir if agent_dir is not None else skill_dir.parent.parent
    journal = Journal(owner, skill_dir.name)
    async with folder_guard(owner, skill_dir.name):
        with anyio.CancelScope(shield=True):
            await _settle(storage, owner, skill_dir.name)
            try:
                plan = await _arm(storage, journal, agent_id, skill_dir, files)
            except BaseException:
                await anyio.to_thread.run_sync(journal.discard)
                raise
            try:
                await _apply(storage, journal, plan)
                if not plan.shared:
                    await anyio.to_thread.run_sync(partial(publish, skill_dir, journal, plan.local))
                await anyio.to_thread.run_sync(journal.commit)
            except BaseException as failure:
                if isinstance(failure, Exception) and await anyio.to_thread.run_sync(
                    partial(journal.published, shared=plan.shared)
                ):
                    logger.warning(
                        f"A skill of agent {plan.agent_id} is published; "
                        f"only its commit record failed: {type(failure).__name__}"
                    )
                else:
                    await _undo_live(storage, journal, plan, skill_dir, failure)
                    raise
            await _finalize(storage, journal, plan)
