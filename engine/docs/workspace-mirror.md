# Workspace mirror and file share links

In S3 storage mode a guest's files live in two places: the host directory bind-mounted at `/home/node/custom-state` (`<STORAGE_LOCAL_ROOT or AGENT_DATA_DIR>/<agent id>`) and the agent's prefix in durable storage, which the web app, the quota ledger and rehydration use. The workspace mirror keeps a fixed set of paths in step between the two, in both directions. A file an agent writes reaches durable storage, and a change made in storage (a file edited in the web app, for example) reaches the guest.

With local storage the agent directory is the storage root, so there is nothing to copy and the mirror is idle. It is also idle in S3 mode when `WORKSPACE_MIRROR_ENABLED=false`: `durable_store()` returns `None`, the worker loop only sleeps, and share links are served from the guest file.

Every "S3" below holds for `STORAGE_BACKEND=gcs` too, where the stored ETag is the object's generation, and for `cloudflare-r2`; what differs is in [gcs-storage.md](gcs-storage.md) and [cloudflare-r2-storage.md](cloudflare-r2-storage.md).

Code: `app/services/workspace_mirror.py` (the pass, the locks, the worker and share-link entry points), `workspace_mirror_plan.py` (pure decisions), `workspace_mirror_ops.py` (one operation per path), `workspace_mirror_sides.py` (what a pass gathers, and the worker's reused storage listings and paused walks), `workspace_mirror_local.py` (generation marker, contained probes), `workspace_mirror_scope.py` (scope and the contained walk), `workspace_mirror_worker.py` (the loop), `workspace_mirror_own_changes.py` (what a company transfer changes in the guest's files) and `agent_materialize.py` (the pull before a start). The manifest is table `agent_workspace_mirror_entries`, read and written through `dao/workspace_mirror_entry_dao.py`. The table is part of the fresh baseline, `local_mode` included. The one existing-database upgrade is the guarded replacement of a `skip_reason` check that does not yet accept `refused` (found in the catalog first, so a rerun takes no lock; rows are kept; [app/scripts/AGENTS.md](../app/scripts/AGENTS.md)).

## When it runs

- **Worker loop.** The `workspace_mirror` loop (worker role) runs every `WORKSPACE_MIRROR_INTERVAL_SECONDS`. It pages the OpenClaw agents, system agents included, in status `running`, `idle`, `stopped` and `error` (50 per page, in id order) and runs one full pass for each whose state directory exists, up to `WORKSPACE_MIRROR_CONCURRENCY` agents at once and never two of one organization (the next agent whose organization is free takes a free slot). Each pass's budget starts when its agent's slot is granted. A full pass both pushes and pulls. The loop's passes reuse an agent's storage listing while no managed write changed it ([Storage listing reuse](#storage-listing-reuse)). A guest tree too large for one pass is walked over several, and the other agents take their turns in between ([Scope](#scope)). An agent is skipped for this round, and tried again in the next, when an OpenClaw upgrade is active, company-transfer cleanup is pending, the per-agent setup lock stays exclusively held for more than one second, or another mirror pass holds the mirror lock. One agent's failure is logged and the loop goes on. Beat and progress-budget details: [runtime/AGENTS.md](../app/runtime/AGENTS.md).
- **Start and rehydrate.** When a start rehydrates (`rehydrate=True`), `AgentManager._apply_guest_state` calls `agent_materialize.pull_durable_state` under the exclusive setup lock it already holds. That is a pull-only pass: storage's side moves to the guest, nothing is written to storage and no quota is charged. Before that pull, a directory without OpenClaw state gets the agent's latest [state snapshot](agent-state-snapshots.md). Afterwards `materialize_agent_files` writes the keys the mirror does not own (anything outside the scope below, except the marker, `.openclaw/` and the paths the snapshot restore just placed). Both first settle an interrupted ClawHub skill replacement ([Skill folder replacement](#skill-folder-replacement)). The pull has its own budget, `START_PULL_BUDGET_SECONDS` (120 seconds). If the directory has no finished generation (see [Marker and generation](#marker-and-generation)) and the pull fails, runs out of budget or has to pause its walk of the guest tree (the start pull is one pass and keeps no walk), the start fails with `WorkspaceRestoreError`. The files pulled so far keep their rows, so the next attempt goes on from there. With a finished generation the failure is logged and the start goes on. OpenClaw upgrades start with `rehydrate=False` and skip all of this.
- **Share link.** `POST /api/gateway/file-links` settles the one requested path before it issues a link (see [Share links](#share-links)).

## Scope

One predicate, `workspace_mirror_scope.in_scope`, decides membership for both the durable listing and the guest tree. Paths are relative to the agent directory.

Mirrored:

- the root files `AGENTS.md`, `HEARTBEAT.md`, `soul.md` and `state.json`;
- every file under `workspace/`, `memory/`, `daily_reports/` and `skills/`;
- every file below `media/outbound/`.

Never mirrored:

- any path with a segment that starts with `.` (this covers `.openclaw/`, the generation marker and the `.mirror-*` temporary files);
- any directory named `node_modules`, `__pycache__`, `venv` or `site-packages`;
- file names (compared case-insensitively) matching `*.sqlite`, `*.sqlite3`, `*.db`, `*.sqlite-*`, `*.db-*`, `*-wal`, `*-shm`, `*-journal`, `*.tmp`, `*~`, `*.swp` or `*.part`;
- paths that cannot be encoded as UTF-8, contain a backslash or a control character, or that `normalize_storage_key` would change;
- everything else in the agent directory, including `openclaw.json`.

The walk lists only regular files and skips symlinks, FIFOs, sockets and devices without opening them. It never follows a symlink and never enters a directory outside the scope. Only files are mirrored, so empty directories are not. A pass walks at most 20,000 units (an entry examined, an empty directory opened, or a directory looked up again to confirm it) and for at most half the pass budget; a tree nested more than 64 levels deep fails the pass. A tree that needs more than one pass is not failed and not listed in part: the walk pauses where it stopped, the pass reports `scan_cut` and compares and deletes nothing, and the agent's next pass goes on from there while the directory's generation holds. Storage and the manifest are read only once the walk has reached the end of the tree, so a path the walk had not reached is unseen, never deleted, and the mirror proves a path absent on the guest before it deletes the stored object for it.

The walk holds what it saw on the guest and nothing else, so neither a change in storage nor a key with an unresolved quota charge restarts it. When a walk that took more than one pass has read the whole tree, it looks every directory it read up again, by name below its parent and without following a link, and each must still be the directory that was read (same device and inode). A directory replaced or moved since, at any depth, makes the walk start over from the root in the next pass (`scan_restarts` in the pass report); names coming and going inside a directory do not, because the per-path checks cover them. The paused walk lives in the worker's memory (a few hundred bytes per file, with no ceiling on the tree) and keeps the directories it is inside open, a descriptor or two per level. The next pass starts a new one when the generation changed, and the walk is dropped when the agent leaves the rounds, when the loop stops and at a restart.

`media/outbound/` and `workspace/` are also the only places a share link can point at.

## Decision rules

The manifest has one row per agent and path: the guest file's inode, size, mtime, ctime and permission bits (`local_mode`) as last seen, the SHA-256 of its bytes, the stored object's etag, size and version token, `skip_reason` (`too_large` or `refused`) and `synced_at`. A row is the base for a path only when its generation equals the directory's current generation (see [Marker and generation](#marker-and-generation)). Without a base, nothing counts as deleted.

A guest file counts as changed when it is gone, when its inode, size, mtime or ctime differ from the row, or when the row carries a `skip_reason`. The stored object counts as changed when its etag or size differ from the row, or when it appeared or vanished.

A change that the engine itself makes in a guest file must not count as the guest's, or an edit or a delete that a member made in storage meanwhile would lose to it. The cleanup after a company transfer therefore sets the inode in the rows of the files that the mirror knows to 0 before it cleans the guest's folder, and records these files as they are afterwards (`expect_own_changes` and `record_own_changes`). A folder that the guest has closed gets the rights of its owner back first, or the files in it would count as gone. Until the end such a file counts as changed. A file that storage still has with a [copy of a key](company-admissions.md#copies-of-the-companys-keys) keeps the 0, so the next pass pushes the clean one.

| Base | Guest | Storage | Action |
| --- | --- | --- | --- |
| none | file | none | push (create) |
| none | none | object | pull |
| none | file | object | compare |
| yes | unchanged | unchanged | nothing |
| yes | changed, file present | unchanged | push (update the object, or create it when it is gone) |
| yes | changed, file gone | unchanged | delete the stored object; a missing root file is pulled back instead |
| yes | unchanged | changed, object present | pull |
| yes | unchanged | changed, object gone | delete the guest file |
| yes | changed | changed | guest gone: pull. Object gone: push. Both present: compare |

An edit beats a delete on either side. A push is conditional on the version token the row recorded, a delete of a stored object likewise, and a delete of a guest file only goes through while the file still matches the row. A lost race leaves the path for the next pass.

**The conflict rule.** Compare is the one place two sides disagree. When the bytes are equal the row is recorded and nothing moves. Otherwise storage's version wins: the guest's bytes are first saved as a conflict copy, then storage's bytes replace the guest file. The copy goes to `workspace/conflicts/` and keeps the original relative path, with `" (conflict YYYY-MM-DD HHMMSS)"` (UTC time of the pass) inserted between stem and suffix, so `workspace/report.docx` becomes `workspace/conflicts/workspace/report (conflict 2026-11-19 101500).docx`. A second copy in the same second gets a number after the stamp, up to 20 attempts. The copy is an ordinary workspace file, so a later pass uploads it.

In pull-only mode (the start path) every action that writes to storage is dropped. Compare still runs, because it only writes to the guest directory.

**File modes.** S3 objects carry no mode, so each row also records the guest file's permission bits (`local_mode`) on every push and every recorded pass. A pull that creates a missing guest file looks at the path's row, from any generation. When that row recorded the same stored etag, the file gets `(local_mode & 0o777) | 0o600`: setuid and setgid never come back, and the owner can always read and write it. Otherwise it gets 0644 less the process umask. A pull that replaces an existing guest file keeps that file's mode, and a conflict copy is 0644. Files the mass-delete guard brings back keep their recorded mode.

## Freezes

A frozen path is left untouched for the pass and decided again in the next one. A path freezes when:

- the guest file was modified less than 5 seconds ago, or the stored object differs from the row and was modified less than 5 seconds ago (the object the row recorded, such as one the mirror just uploaded, never waits);
- the guest file has more than one hard link;
- the stored object is larger than the mirror cap, 100 MiB (the largest tier's per-file limit);
- another path differs from it only by case;
- a scope directory (`workspace`, `memory`, `daily_reports`, `skills`, `media`, `media/outbound`) exists as something other than a real directory, which freezes everything below it;
- the walk did not list it but something that is not a regular file, such as a symlink or a blocked parent, sits on the path;
- it is under a skill folder whose replacement is unfinished ([Skill folder replacement](#skill-folder-replacement)): nothing below `skills/<folder>/` is pulled, pushed or deleted until the folder is settled;
- a guest-side operation on it fails with a path-specific error, such as permission denied on a file or directory the guest locked down, or a conflict name that is too long. Host-wide errors (no space left, disk quota, I/O error, read-only file system, out of memory or file descriptors) stop the pass instead;
- the guest changes it while the mirror works on it (moved, replaced, grown past the cap), the stored object vanishes or grows past the cap, no free conflict name is left, a delete has no recorded version token, the key has an unresolved storage accounting claim (`StorageKeyPendingError`), or a conditional write to it kept racing (see [Failures of one object](#failures-of-one-object)).

## Skill folder replacement

A ClawHub install replaces `skills/<folder>/` in storage and in the guest's tree (`storage_runtime/skill_replacement.py`; the journal is `skill_journal.py`, the guest-folder swap `skill_local.py`). The journal sits at `<agents root>/_skill_installs/<agent directory name>/<folder>/`, outside both trees, so neither the guest nor a mirror pass sees it. Before the first destructive call it holds a backup of every object the install changes (`bak/<n>`, written one object at a time and each at most `MAX_SKILL_SIZE`, so memory never holds the previous tree), the staged new files (`new/`) and, written last and atomically, `plan.json`. A journal without a plan changed nothing or is being deleted.

- **Steps.** Every change is one conditional call: a write on the version backed up, a creation where nothing was, a delete on the version backed up. The step is announced (`run`) in `progress` first and recorded as soon as it returns: `done` with the storage version its write produced, or `skip` when storage refused it.
- **Behind the legacy fallback.** With `STORAGE_LOCAL_FALLBACK_ENABLED` (the default) S3 is wrapped in a `FallbackStorageBackend` whose fallback is the guest's own tree. A replacement and every settlement of it (a start, a mirror pass, the next install) address the primary alone (`_journaled_store`): through the wrapper a delete would remove the guest's copy, a create would refuse a path only the guest holds and a read would promote it, so the guest's files would change a step at a time instead of by the checked swap. A file only the guest's folder holds, not yet in storage, is replaced with the folder and comes back with a rollback.
- **Whose object it is.** Only the recorded version proves the engine wrote an object; equal bytes prove nothing, since an editor can save them too. A stop between a write and its record leaves an object the engine cannot attribute. It is never rewritten, deleted or put back: the replacement is finished around it, so a stop right after a write ends in the new skill and any other stop before the folder was published in the old one. How strong the version is depends on the backend: a local version is the modification time, size and digest read back after the write, so a save with the same bytes within the same clock tick is not told apart, and an S3 ETag is the content itself unless the bucket is versioned.
- **Settling.** `settle_skill_replacements` takes the per-folder flock (never waiting) at a guest start (`pull_durable_state`, `materialize_agent_files`), in every mirror pass and before the next install. It undoes, newest step first, the objects it still finds at the recorded version, leaves what it cannot attribute, finishes or restores the guest's folder, invalidates the skills context and deletes the journal. `plan.json` is unlinked, and the directory synced, before the rest of the journal is removed, so a stop while the journal is released never leaves what reads as an unfinished plan. Recovery reads one object at a time, keeping its digest and version and never its bytes.
- **Blocked.** An object the repair would have to overwrite or delete that was edited, deleted or created since, or a guest folder edited since the plan was armed, is never touched: `blocked.json` lists the paths with hashes only, the journal stays, the folder stays unpublished and the mirror freezes it. An install answers `❌ Install blocked`, a manual import 409. A live install whose guest folder was edited meanwhile fails instead (`❌ Install failed`) and puts storage back. Fix the objects `blocked.json` names, or delete the folder's journal to give the plan up, and the next start settles it.
- **Company transfer.** The cleanup settles what it can first. An error that may pass, such as a full disk or a store that does not answer, ends the attempt before anything else changes, and so does a folder that someone else holds. After eight failed attempts, some 20 minutes, the cleanup goes on without such a folder, or one that the guest closed would keep its agent for ever. Then it replaces [copies of a key](company-admissions.md#copies-of-the-companys-keys) in the stored files, and last in the journal of each folder that stays unsettled. A file that had one no longer matches `plan.json`, so only deleting the journal settles such a folder.
- **Start.** The guest never consumes a half replaced folder: `materialize_agent_files` skips an unsettled folder's files, with the mirror on as well. When storage is the guest's own tree (local storage) those files are the guest's, so `pull_durable_state` and `materialize_agent_files` refuse the start with `WorkspaceRestoreError`, naming the folder and its journal. A start that does not rehydrate (`rehydrate=False`, such as an OpenClaw upgrade) settles and pulls nothing, but it refuses the same way, before any state is written, while such a folder is unfinished (`agent_materialize.refuse_half_replaced_skills`, which only reads), so it never mounts those files; where storage is beside the guest's tree the guest's folder is whole and the start goes on. The next rehydrating start, mirror pass (S3) or install settles the folder.
## Mass-delete guard

If a pass would delete at least 20 files on one side, and those deletes are at least half of the agent's manifest rows for the current generation, the mirror reads it as a side that vanished, not a clean-up, and logs a warning. The guard works in both directions:

- Held-back deletes of stored objects (the guest tree vanished) become pulls, so storage restores the guest files.
- Held-back deletes of guest files become uploads, so the guest restores storage. This covers an agent prefix that was wiped, or an engine pointed at the wrong bucket, once anything in scope is listed there again. A pull-only pass at start drops these deletes instead, so the guest keeps its files and the next full pass uploads them.

The pass also drops the manifest rows of the held paths. A path without a row has no base, so later passes only copy it across and never delete it, even when the restore takes several passes (a budget cut, a full storage limit, a provider error).

A member's delete in the web app never reaches the guard. In S3 mode `DELETE /api/agents/{id}/files/content` (a file or a whole folder; `_delete_workspace_file` in `app/api/files.py`) deletes each stored object through the storage facade, and the facade's local fallback (`STORAGE_LOCAL_FALLBACK_ENABLED`, on by default) deletes the guest copy in the same request. The next pass sees both sides gone and drops the rows, so a member's bulk delete is not undone. Empty folders can stay on the guest disk. With the fallback off only storage loses the files, and a delete of 20 or more files that are at least half the agent's mirrored files is restored by the guard: delete in smaller batches, or on the guest side.

## Empty-storage guard

If storage lists nothing in scope for an agent (no listed object and no root file) while the manifest holds rows of the current generation that reached storage, the mirror reads it as a wrong or wiped bucket, not as deletes. The pass takes no action for that agent, in full and in pull-only mode, and logs a warning. A share-link sync for the agent answers 503 `file_sync_busy`. A side effect when the local fallback is off (see the mass-delete guard above): deleting the agent's last stored in-scope file in the web app leaves the guest copy in place. As soon as storage lists anything in scope again (a member uploads a file, or the default-skill push writes `skills/`), this guard ends and the mass-delete guard above holds the guest deletes back.

## Marker and generation

The file `.maraclaw-mirror-generation` in the agent directory holds a UUID (ASCII, at most 64 bytes, written with fsync), followed by ` pending` until a pass of that generation finishes without running out of budget, pausing its walk of the guest tree or stopping on an error. Only a finished generation is a base for the start path. A marker written before this state existed (a bare UUID) counts as finished. Each manifest row records the generation of the directory it described. A directory without a valid marker (new, wiped, restored from a backup, or a marker that is missing or garbled) gets a new pending one, and every old row stops being a base. Anything else on the marker path (a directory, a symlink, an unreadable file) is renamed to `.maraclaw-mirror-generation.displaced-<hex>` next to it and never deleted; it is outside the scope. Nothing is then treated as deleted: paths on both sides are compared and paths on one side are copied across. A finished pass deletes the rows of other generations and of paths that left the scope. The marker is outside the scope, so it is never uploaded or restored.

## Quota behaviour

Pushes go through the managed S3 backend, so every mirrored file is charged against `storage_limit_bytes` and refused above `max_file_size_bytes` like any other managed write ([managed-storage-quota.md](managed-storage-quota.md)). Per path:

- **413 `storage_file_too_large`**, or a guest file above 100 MiB (never sent): the row is recorded with `skip_reason` `too_large` and counts as `too_large` in the report. The file is offered again once it changes or an hour has passed.
- **507 `storage_quota_exceeded`**: the rest of the pass's uploads are skipped and a warning is logged. Nothing is recorded, so every later pass tries again. Pulls and deletes continue.
- An unresolved accounting claim on the key freezes that path.
- **503 `storage_accounting_unavailable`** (the quota ledger's lock or database did not answer): never a refusal. The pass skips the rest of its uploads and deletes of stored objects, records nothing for them and tries them again next pass; pulls continue.
- Any other error, such as a denied or throttled provider call, a 5xx, a transport error or a database error, stops the pass, except the failures of one object described next. Paths already finished keep their rows. The worker logs it and retries the agent next round.

## Failures of one object

`storage_runtime/object_failures.py` classifies, at the storage boundary, the failures that spoil one object and say nothing about the bucket, the credentials or the host. The pass counts and logs such a path (with the agent and the path) and goes on, so paths sorted after it still push, pull and delete in the same pass.

- **Transient** (`StorageConditionalRaceError`; a `StorageDeleteFailedError` whose provider codes are absent or only `InvalidObjectState`): the path freezes for this pass, counts in `failed`, and is tried again by the next pass. Nothing new is recorded for it, except after a failed download (a pull or a compare): the path's current row is dropped at once, before the next path runs, so an older row can never plan a delete of the stored object that failed to download (for example once the object later equals the old row again and the guest file is gone). A failed upload or delete keeps its row. A database error while dropping the row stops the pass.
- **Permanent** (`InvalidObjectState` on a download, an archived object, raised as `StorageObjectRefusedError`, which is still a `ClientError`; `ManagedKeyError`): the path gets a row with `skip_reason` `refused`, counts in `refused`, and is held: nothing moves while its guest file is unchanged and an hour has not passed since the attempt, and each held pass still counts it in `refused`. After the hour, or once the guest file changed, it is tried again; success replaces the row, and a path gone from both sides loses it.
- **The row is no deletion base.** It records the guest file's stamp (zeros when the guest has none) and never the stored object's ETag, size, token or hash, whatever row the failed attempt replaced. A missing guest file beside a stored object plans a pull, never a delete of the object, and the stored object is neither deleted nor overwritten while it stays unreadable.
- **The generation does not finish.** A pass with a `failed` or `refused` path leaves `finished` false, so the generation marker stays pending. A refused path counts in every pass its row stands, also when that pass freezes it (a hard-linked or still settling guest file, a case collision) and plans nothing for it. A pull-only restore of such a directory still fails with `WorkspaceRestoreError` after it pulled everything else (those rows are kept), until the object can be read (restored from the archive) or is deleted.
- **Not per-object:** `AccessDenied` (also in a `DeleteObjects` answer, so a `StorageDeleteFailedError` that carries any other code, alone or mixed with `InvalidObjectState`, is not classified), credentials, throttling, 5xx, transport, accounting and database errors and host errnos stop the pass as before.
- A share-link sync (`sync_path`) offers a held path again at once and lets every one of these errors reach the caller.

Transfers stream. A push hashes the guest file in chunks and then sends it from the same open descriptor; if the file changed while it was sent, the row keeps the stamp that was read and no content hash, so the next pass pushes the file again rather than calling the two sides a conflict. A pull and a conflict write land in a temporary file renamed into place: the pass names the stored object by the ETag and size its listing showed and makes one GET conditioned on that ETag (no HEAD first), which the engine hashes and writes straight into the `.mirror-*` file beside the destination, so each pulled byte is written to disk once and no copy goes through the process temp directory. A stored object that was replaced after the listing (a failed condition, even by bytes of the same size), a body that ends before its announced length and an object past the cap leave the guest file as it is, remove the temporary file and freeze the path until the next pass, and no manifest row changes. A cancelled pass stops the copy and removes the temporary file once the worker has returned. Neither direction holds a whole file in memory.

Mirroring never blocks the guest from writing to its own disk. The quota limits what reaches storage. The measured workspace disk allowance is a separate soft quota ([guest-containers.md](guest-containers.md#workspace-disk-quota)).

## Locks

Two per-agent flocks, always taken in this order: the setup lock, then the mirror lock. Never the other way round.

- The setup lock is the one `setup_workspace_lock` uses. The mirror takes it shared through `guest_write_section`, which first checks that no OpenClaw upgrade is active, waits at most one second for the lock, then checks that company-transfer cleanup is not pending. Start, stop and replacement hold it exclusively.
- The mirror lock is `<agents root>/_setup_locks/<agent id>.mirror.lock`, held exclusively. The worker does not wait for it (it skips the agent); a share-link sync waits up to 10 seconds.
- `reconcile_agent` takes no locks. The pull in the start path runs under the exclusive setup lock alone, which already keeps the worker and link syncs out.

A pass stops scheduling work after `PASS_BUDGET_SECONDS` (20 seconds, of which the walk may use half); the start-path pull uses `START_PULL_BUDGET_SECONDS` (120 seconds) instead. Paths not reached wait for the next pass.

## Storage listing reuse

Listing storage is the costly half of an idle pass: one flat LIST sequence per scope prefix (five) and a HEAD per root file (four), for every agent at every interval. The worker therefore keeps each agent's last full listing in its own memory and reuses it, without those requests, while nothing was written to the agent's managed storage since. The local walk and the manifest read still run on every pass, so guest changes are found as before, and every decision, freeze and guard above applies to a reused listing unchanged.

- **Change stamp.** `agent_storage_usage.change_stamp` advances in every managed storage transaction: `agent_storage_dao.lock_usage`, which each of them takes first, moves it in that same transaction (reservations, settlements, refunds, unknown-outcome marks, batch writes, batch deletes and restores). It moves even when no byte count changes (a same-size overwrite) and for a reservation that never settles ([managed-storage-quota.md](managed-storage-quota.md)).
- **Reuse.** A pass reads the stamp before it lists. It reuses the kept listing when the stamp equals the one read before that listing and the listing is younger than `WORKSPACE_MIRROR_LISTING_BACKSTOP_SECONDS`; otherwise it lists in full. While a managed operation of the agent is unresolved (a write or delete in flight, or one whose outcome is unknown), the provider request may still land after any listing, so the pass lists in full and keeps nothing.
- **What is kept.** A pass takes its agent's listing out and keeps one again only when it got to the end: a listing an error interrupted, a pass an error stopped, a pass its budget cut and a pass the empty-storage guard held keep nothing, so the next pass lists in full. A pass whose walk of the guest tree paused reads no storage and leaves a kept listing alone; once the walk has ended, the listing is judged by the stamp and the backstop like any other. A listing of more than 20,000 objects (a pass's entry bound) is never kept. The pass's own uploads and deletes move the stamp like any managed write, so they cost the next pass one full listing; the mirror never discounts its own writes.
- **Memory.** The listings live in the worker loop. They start empty when the loop starts, so after a restart the first pass of every agent lists in full, and the agents the last full round did not page (deleted, or no longer in a mirrored status) are dropped at the end of each round. The start-path pull and share-link syncs never reuse a listing.
- **Writes that bypass the managed ledger** (an operator's sync into the bucket, a bucket or object restore, replication) do not move the stamp. The worker sees them only at the backstop, once the kept listing is `WORKSPACE_MIRROR_LISTING_BACKSTOP_SECONDS` old, or after a restart. While the empty-storage guard holds an agent nothing is kept, so a bucket restored after a wipe is seen by the next pass. Such writes break the [exclusive ownership](managed-storage-quota.md#scope) the quota ledger assumes in any case.

## Settings

| Setting | Default | Meaning |
| --- | --- | --- |
| `WORKSPACE_MIRROR_ENABLED` | `true` | Turns the mirror, the start-path pull and S3-served share links on. Only S3, GCS or R2 storage has anything to mirror. |
| `WORKSPACE_MIRROR_INTERVAL_SECONDS` | `60` | Seconds between worker passes, 10 to 3600. |
| `WORKSPACE_MIRROR_CONCURRENCY` | `4` | Agents the worker loop mirrors at once, 1 to 32, never two of the same organization. Each in-flight agent moves one file at a time in chunks, so this also bounds the mirror's memory. |
| `WORKSPACE_MIRROR_LISTING_BACKSTOP_SECONDS` | `3600` | Longest time the worker reuses an agent's storage listing while its change stamp holds, 0 to 86400; 0 lists every pass. Writes that bypass the managed ledger reach the guest only after this (see [Storage listing reuse](#storage-listing-reuse)). |
| `FILE_SHARE_LINK_TTL_SECONDS` | `900` | Lifetime of a share link, 60 to 86400. |
| `PUBLIC_BASE_URL` | empty | Required to mint share links. |

With S3 storage and `STORAGE_LOCAL_FALLBACK_ENABLED`, the facade builds the fallback backend with `promote=not WORKSPACE_MIRROR_ENABLED`, so the legacy local files are not copied into S3 while the mirror is enabled. The mirror itself works on the S3 primary only.

## Known limits

- A stored object larger than 100 MiB is never pulled, and a guest file larger than 100 MiB is never pushed.
- Files settle for about 5 seconds before they move. A share link requested less than 5 seconds after someone else changed the stored object (for example a web app edit) answers 503 `file_sync_busy`; retrying works.
- The first pass of a large agent spans several passes, because a pass stops at 20 seconds. So does the walk of a guest tree of more than 20,000 entries ([Scope](#scope)): nothing in it moves until the walk has reached the end, and a tree whose directories the guest keeps replacing is walked again from the start each time. The pass that ends the walk spends what is left of its 20 seconds on the transfers, and the walk is not kept past it, so a long import whose transfers do not fit is walked again, over several passes, before the next batch moves.
- The walk tells directories apart by device and inode. A directory the guest replaced by one that was given the same inode number (filesystems reuse them) goes unnoticed by the confirmation; the per-path checks before each transfer and each delete are what remain.
- S3 objects carry no mode. A file whose stored bytes changed elsewhere (a web app edit, for example) no longer matches the etag its row recorded, so it comes back 0644 after a wiped disk (see File modes under [Decision rules](#decision-rules)).
- The quota ledger counts only current objects, so on a versioned bucket every mirror overwrite or delete leaves a noncurrent version that costs money and is never metered. `python -m scripts.s3_lifecycle` checks for the lifecycle rule that expires them and adds it ([managed-storage-quota.md](managed-storage-quota.md#scope)). On GCS run `python -m scripts.gcs_lifecycle` instead ([gcs-storage.md](gcs-storage.md#noncurrent-versions-soft-delete-and-retention)). R2 has no such rule to apply ([cloudflare-r2-storage.md](cloudflare-r2-storage.md#retention-lifecycle-and-locks)).
- Guest root files are never deleted from storage; a missing one is restored.
- A write to an agent's prefix that bypasses the managed backend (an operator's sync, a bucket or object restore, replication) reaches the guest only when the worker lists that agent in full again: at most `WORKSPACE_MIRROR_LISTING_BACKSTOP_SECONDS` (one hour by default) later, or after a restart ([Storage listing reuse](#storage-listing-reuse)).
- A pull or a conflict replaces the guest file by rename. A process that keeps the old file open (for example a shell appending to `workspace/out.log`) keeps writing to the replaced file, and those writes are lost. Two short races remain: a guest write between the engine's last check and its rename, and a guest save between the engine's check and its delete of a file that was removed in storage.
- Files and directories the engine creates on the guest disk belong to the engine's user. That works only because the engine image's `maraclaw` user and the guest's `node` user are both uid 1000.
- With a custom `S3_ENDPOINT_URL` (MinIO and similar), presigned URLs come back relative, so `/f/` downloads stream through the engine instead of redirecting: one provider GET pinned to the object's ETag, relayed a chunk at a time as the recipient takes them, with no temporary copy. GCS does the same whenever its credentials cannot sign ([gcs-storage.md](gcs-storage.md#signed-urls-or-the-engines-own-stream)). R2 does not: it signs a complete URL on its own origin, so its links redirect ([cloudflare-r2-storage.md](cloudflare-r2-storage.md#signed-urls)).
- At rehydrate, stored keys outside the mirror scope (for example a `workspace/data.db` uploaded in the web app) are still copied over the guest's copy, as before the mirror, unless a state snapshot restore placed that path at the same start. The mirror never pushes those files, so guest edits to them revert at the next start.
- A glob wipe such as `rm -rf workspace/*` leaves the dot-named marker in place, so only the mass-delete guard holds the deletes back. A wipe of fewer than 20 files, or of less than half the mirrored files, reaches storage as deletes. The same thresholds apply the other way: a wipe of the agent's stored prefix that small reaches the guest as deletes once storage lists anything in scope again.

## Share links

An agent that has to hand a file to something outside its container (a remote MCP tool, a webhook, an email sent by a remote service) asks the engine for a temporary public download URL.

### POST /api/gateway/file-links

Authenticated with the agent's gateway key in `X-Api-Key`. Request body (extra fields are rejected):

- `path`, a string of 1 to 1024 characters. It can be relative to the agent directory (`workspace/report.docx`), an absolute guest path starting with `/home/node/custom-state/`, or a `.openclaw/workspace/...` path, which reads as `workspace/...`. An empty path, a `..` segment, a NUL byte or any other absolute path is refused.

Only a path that is in scope and under `workspace/` or `media/outbound/` can be shared, and the guest path must be a regular file with a single hard link.

Response 200: `url`, `expires_at`, `expires_in_seconds` (`FILE_SHARE_LINK_TTL_SECONDS`), `filename` and `size_bytes`. The URL is `<PUBLIC_BASE_URL>/f/<token>/<percent-encoded filename>`.

Order of work: normalize and check the path, stat the guest file, read `PUBLIC_BASE_URL`, then (with a durable store) sync that one path to storage, then mint the token. The sync applies the same decision rules as a pass, with three differences: a guest file written a moment ago is not held back for settling, a `too_large` row is not backed off, and a guest file whose stored object was deleted is left in place (the request answers 404 and the next pass, which has the mass-delete guard, decides). Without a durable store (local storage, or the mirror disabled) the size is the guest file's size and nothing is synced.

Errors are JSON. Coded ones carry `{"detail": {"code", "message", ...}}`; the 401 detail is a plain string.

| Status | Code | When |
| --- | --- | --- |
| 400 | `invalid_path` | The path cannot name a file inside the agent directory. |
| 400 | `path_not_shareable` | Not under `workspace/` or `media/outbound/`, out of scope, or the file has more than one hard link. |
| 401 | none | `Missing X-Api-Key header` or `Invalid API key`. |
| 404 | `file_not_found` | Nothing at the path, something that is not a regular file there, or (S3) the stored object was deleted. |
| 409 | `file_conflict` | S3 only. A newer stored version replaced the file and the guest's bytes were saved at `conflict_path` (a field of the detail). |
| 409 | update gate code | An OpenClaw upgrade is active (S3 only; see [openclaw-updates.md](openclaw-updates.md)). |
| 413 | `storage_file_too_large` | S3 only. Above the plan's per-file limit, or above 100 MiB. |
| 422 | none | The body failed validation. |
| 423 | `transfer_cleanup_pending` | S3 only. Company-transfer cleanup is pending for the agent. |
| 503 | `public_base_url_not_configured` | `PUBLIC_BASE_URL` is empty. |
| 503 | `file_sync_busy` | S3 only. The mirror lock or the setup lock stayed taken, the path cannot settle yet (see Freezes), or it changed during the sync. |
| 503 | `file_share_unavailable` | The token store (Redis) is unreachable or would not accept a new token. |
| 503 | `storage_accounting_unavailable`, `storage_accounting_pending` | S3 only. Storage quota accounting, see [managed-storage-quota.md](managed-storage-quota.md). |
| 507 | `storage_quota_exceeded` | S3 only. The upload does not fit the agent's storage allowance. |

### GET and HEAD /f/{token}/{filename}

Public: no login, the unguessable token in the URL is the credential. The router is `file_shares.public_router`, mounted without the `/api` prefix. `web-e` proxies `/f` to the engine in dev (Vite) and in production (Caddy).

- The token is `secrets.token_urlsafe(32)`. Redis holds `<REDIS_KEY_PREFIX>:file-share:<sha256 of the token>` with the JSON `{agent_id, path}`, set with `NX` and the TTL (three attempts to find a free token). The raw token is never stored. A download does not use the link up: it stays valid until the TTL runs out. There is no revocation.
- `filename` has to equal the shared file's own name, so tools see a normal name and extension.
- Every unusable token answers the same `404` with `{"detail": "Not found"}`: unknown, expired or unreadable token, a wrong filename, a path that is no longer shareable, an agent that could no longer mint a link (it fails the gateway key check: deleted, stopped, expired or its company disabled; or company-transfer cleanup is pending for it), a file that is gone, not a regular file or hard-linked. If Redis is unreachable the answer is `503` `File sharing is temporarily unavailable`.
- Local storage (or the mirror disabled): the guest file is streamed through contained descriptors. `Content-Length` is its size at open, and no more bytes than that are sent.
- S3, GCS or R2: the engine first checks the stored object and answers 404 when it is missing or a directory marker. `HEAD` is then answered from the stored size, never with a redirect. For `GET` the engine asks the store for a presigned URL valid for 60 seconds (`presign_download_url(..., inline=False, expires_in_seconds=60)`). When it is an absolute `http(s)` URL the answer is `302` with `Location`. Otherwise the engine opens one GET pinned to the version it just read (`If-Match`, plus `VersionId` when the object has one) and relays it as the recipient takes each chunk, so the first bytes leave before the provider has finished the object; an object that is gone or was replaced by then is the same 404 as any unusable token, and one replaced mid-transfer ends the response short. The link serves the stored object, so a later guest edit shows up once the worker has pushed it.
- Headers: `Content-Disposition: attachment` with the file name, `Content-Type` guessed from the name (`application/octet-stream` if unknown), `X-Content-Type-Options: nosniff`, `Content-Security-Policy: sandbox`, `Cache-Control: private, no-store`, `Referrer-Policy: no-referrer`, plus `Content-Length` set to the file's size when the engine streams it or answers `HEAD`. `HEAD` returns the same headers without a body.

Anyone who holds the URL can download the file until it expires. `PUBLIC_BASE_URL` must be an address the remote tool can reach, which means an internet-reachable one: `localhost` or a Docker network name does not work for a tool running elsewhere. For local testing use a tunnel as in [https-tunnel-testing.md](https-tunnel-testing.md).

Tokens stay out of the stack's own logs. The engine's request log line records the route template `/f/{token}/{filename}`, not the token, `uvicorn.access` is set to WARNING, and the bundled Caddy (`web-e/docker/Caddyfile`) deletes `request>uri` from its access and error logs. `file_share_links.py` logs the agent, path, size and TTL only. A TLS terminator, load balancer or CDN in front of the stack (ALB or CloudFront access logs, for example) records the full URL, token included. The token is a bearer secret until it expires (`FILE_SHARE_LINK_TTL_SECONDS`, 900 seconds by default), so restrict who can read those logs, strip the path there, or keep the TTL short.

### The seeded skill

`file-share-links` is a default skill (`skill_seeder.BUILTIN_SKILLS`, `is_default`, category `development`). Its content is `agent_template/skills/file-share-links/SKILL.md`, read at seed time through `TEMPLATE_SKILL_FOLDERS`, so editing that file edits the seeded skill. It tells the agent to call the endpoint with `$MARACLAW_API_BASE` and `$MARACLAW_GATEWAY_API_KEY` right before the tool call, to put the returned `url` in the tool's file or URL field, to share only what the user asked for, never to echo the key, and never to fall back to sending the local path.

New agents get the file through the workspace scaffold. Existing agents get it from `push_default_skills_to_existing_agents`, which the process that runs the seeds starts as a background task after startup. The system setting `default_skills_sync_hash` stores `{"hash", "files": {"<folder>/<path>": sha256}}`. The hash covers the folder, path and content of every default skill file, so editing a default skill's content triggers a sync at the next start. Per agent file: a missing file is created; one already equal to the new content is left alone; one still equal to what the previous complete sync pushed is replaced with a version-conditional write; any other (the owner edited it, or no earlier record exists) is kept and logged. Files dropped from a default skill are never deleted. One agent's failure is logged and skipped, and the setting is recorded only after every agent succeeded, so the next startup retries.
