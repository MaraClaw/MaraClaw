# OpenClaw upgrades

A platform admin publishes one **global** notice. Each agent upgrades its own guest container to the configured `MARACLAW_OPENCLAW_IMAGE` through a worker-run cutover with full-state rollback. Fresh-only schema: `scripts/schema_baseline.sql` (`openclaw_update_notices`, `openclaw_update_runs`, `agents.openclaw_image_id`).

## Existing installations: deployment warning

**Prepare the schema before deploying this code to an existing installation.** The fresh-only baseline uses `CREATE TABLE IF NOT EXISTS`; rerunning bootstrap does **not** alter an existing `agents` table. The new nullable `agents.openclaw_image_id VARCHAR(200)` column requires operator-coordinated schema preparation before deploying the API or workers, along with the upgrade notice/run tables. Without that column, ordinary `AgentDAO` selects fail with PostgreSQL `UndefinedColumn`, not only upgrade requests. This feature supplies no migration SQL patch and does not update existing database schemas automatically.

Lifecycle/setup code also requires the additive `agent_start_retry_metadata` and `agent_setup_mcp_work` tables, including their constraints/indexes and the start-retry synchronization trigger/function. They are fresh-only baseline definitions, not an automatic production database upgrade. See [schema prerequisites](guest-containers.md#schema-prerequisites) for the surrounding setup/start/deletion tables. Keep the existing upgrade journal, snapshot and rollback machinery; the retry sidecar and optional MCP queue do not replace it.

## HTTP contract

Mounted under `API_PREFIX`. `Notice = {id, title, body, mandatory, created_at(ISO)}`, `Run = {id, state: pending|cutover|succeeded|failed, failure_code|null}`, `AgentUpdate = {notice|null, run|null, required, can_upgrade}`.

| Route | Access | Result |
|---|---|---|
| `POST /admin/openclaw-updates` `{title<=200, body<=1000, mandatory, request_id}` | platform admin only | `{notice, recipients}`: **201**, or **200** when `request_id` replays (no new notifications) |
| `GET /openclaw-updates/{notice_id}` | any authenticated user | `{notice, agents:[{agent_id, name, status, update: AgentUpdate}]}`, only agents the caller can access; `can_upgrade` = manage access |
| `GET /agents/{id}/openclaw-update` | use access or better | `AgentUpdate` |
| `POST /agents/{id}/openclaw-update` `{notice_id}` | manage access | `Run`: **202** new for running, idle or stopped agents with an existing container; **200** existing active or succeeded run; **409** `{"code":"openclaw_update_not_running"}` for an ineligible agent; 404 unknown notice |

To recreate a legacy guest after `guest_recreation_required`, request an update
with a notice that has no successful run for that agent. A stopped guest can be
updated without starting it first and remains stopped after readiness validation.
If no usable notice exists, a platform admin must publish a new notice. Reusing a
notice with a succeeded run only replays that result; it does not recreate the guest.

Managers can also read `GET /api/agents/{agent_id}/lifecycle` for recorded runtime, setup, start retry metadata, optional MCP results, the safe upgrade projection and policy availability. It is database-only; `as_of` is UTC projection time, not a live readiness observation. Neither its capabilities nor `can_upgrade` promise Docker readiness or sufficient capacity. See [recorded lifecycle state](guest-containers.md#recorded-lifecycle-state).

Publication inserts the notice and one `openclaw_update` notification (`ref_id` = notice, link `/app/updates/{notice.id}`) per **active non-platform membership with an active identity and tenant**, org admins included, in one `INSERT … SELECT` transaction. Tenant broadcast (`/notifications/broadcast`) is unchanged.

## Which notice applies

A notice is *outstanding* for an agent when it is newer than the agent (agents created after a notice are current) and no successful run exists for that notice or a newer one. The default view is the newest outstanding **mandatory** notice, else the newest outstanding optional one; a later optional notice never waives an outstanding mandatory one. `required` is true only for a mandatory notice. Failed runs, including `rollback_failed`, leave the notice outstanding.

## Gates

| Condition | Work (new chat/IM/A2A turns, native claims and execution) | Guest-visible writes, start/stop |
|---|---|---|
| run `pending`/`cutover` | HTTP **409** `{"code":"openclaw_update_in_progress"}` | same 409 |
| outstanding mandatory notice, no active run | HTTP **423** `{"code":"openclaw_update_required","notice_id"}` | allowed |

Seams: `openclaw_routing.prepare_openclaw_message` (before model/config side effects), `openclaw_routing._run_inbox_wake` (before native claims; background work stays pending), and `openclaw_gateway_rpc.execute_gateway_turn` (under guest-write exclusion, before execution). Shared claims use `openclaw_shared_dispatch.claim_ready_shared`; ordinary claims use `openclaw_native_claims.claim_ordinary_turn`. The app handler in `main.py` maps `OpenClawUpdateGateError` to HTTP; chat sockets send `turn_rejected` with `reason` = the code (+ `notice_id` for required). Settings, reads, downloads, the independent report/heartbeat/send-message APIs and the upgrade request stay open. The public poll and setup-guide GET routes are removed.

Guest-visible writes (`files.py` PUT/DELETE content, restore, import-skill/clawhub/url, `/files/upload`, `/chat/upload` with an agent, and API-key rotation via `POST /agents/{id}/api-key`) run in `guest_write_exclusion`/`guest_write_section`: gate check, **shared** `setup_workspace_lock`, recheck. API-key rotation holds this exclusion across both the database hash update and guest key-file write so rollback cannot restore a mismatched key. MCP installations and skill/tool assignments are database rows (`mcp_installation.py` touches no agent files); `openclaw.json` MCP/skill/plugin entries are guest-owned and the engine only rewrites the file in the gated work path (`prepare_openclaw_message`) and in cutover starts, which preserve those entries. Agent start/stop use `locked_fresh_agent` (gate, exclusive lock, fresh row re-read, recheck); reconciliation stops and deletion teardown take the exclusive lock.

The durable start reconciler defers an active upgrade by ten seconds without cancelling pending intent or counting a Docker attempt; it can continue processing other agents. Normal attempt reservations use database-time backoff of 10, 20, 40, 80, 160, then 300 seconds capped at 300, with bounded due batches and operator intervention for configuration/ownership refusals. [Optional MCP work and exact-server retry](guest-containers.md#optional-mcp-warnings-and-exact-server-retry) require completed required setup and honor active-upgrade exclusion; they do not replay keys/files/hooks, container start or successful imports.

Upgrade gates are separate from [new-work eligibility](guest-containers.md#new-work-versus-manual-stop): timestamp expiry (including equality) and inactive owner/identity/tenant block new work. Manual Stop retains existing queue semantics rather than becoming a global queue disable. Runtime state and upgrade notice state alone are not proof that work is eligible.

## Image preparation and retry

- Bare references without a digest or repository slash (for example, `openclaw:2026.10.10` or `openclaw`) are local-only. Before publishing a notice, build the configured version with `./build-openclaw-local-dockerfile.sh` from the guest image project, using the same Docker daemon as the worker. Keep the configured image tag and build version aligned; do not retag an older release as the target version.
- Namespaced/registry references and all digest-pinned references are freshly pulled during upgrades, even when cached. A registry failure never falls back to a cached image. The pull is bounded by `OPENCLAW_GUEST_IMAGE_PULL_TIMEOUT_SECONDS` (default 1800 seconds). A timed-out pull is reported the same way as any other failed pull: `pull_failed`, with the old guest untouched.
- Ordinary starts apply the same local-only rule. Before admission, a missing bare reference or image id fails the start without a pull, and a missing registry or digest-pinned image is pulled once under the same timeout. An image that is already present is not pulled again on an ordinary start. See [guest image before admission](guest-containers.md#guest-image-before-admission).
- A missing local image fails with `pull_failed` without pulling or touching the old guest. Prepare the exact target image, then retry the same notice with `POST /agents/{id}/openclaw-update` and its `notice_id`. An outstanding mandatory notice still gates work until an upgrade succeeds.

## Cutover (worker role only)

`openclaw_update_worker` polls active runs every 5 s. A separate task reconciles successful-run artifacts at startup and every 60 s, paging through runs completed in the last 30 days without blocking active polling. Exclusion is the per-agent `setup_workspace_lock` flock on the shared filesystem: whoever holds it owns the run. No leases, heartbeats or fencing.

1. Pending: inspect a bare, non-digest local reference once, or fresh `docker pull` of a namespaced/registry or digest-pinned reference; capture its immutable id. Failure, including a pull timeout → `pull_failed`, old guest untouched. A target whose OpenClaw version cannot be read (the one-off container of [the version guard](#one-way-schema-floor) fails or prints no version) fails the same way. Agent outside running/idle/stopped, expired, setup-incomplete or without an existing guest → `not_running`. Under the exclusive lock and before anything is journaled, a target that runs an older OpenClaw than the one that last wrote the agent's state → `downgrade_refused`: nothing is stopped, renamed, snapshotted or started, and the agent keeps its guest and its pin.
2. Under the exclusive lock, journal old container id/image/port, target and canonical/parked names in `journal`, CAS `pending → cutover`. Snapshot paths are derived from the agent directory and full run UUID.
3. `restart=no`, stop and rename the old container to `maraclaw-agent-<full-agent-UUID>-prev-<run8>`; snapshot the **whole** agent directory to `_upgrade_snapshots/<run>` (copy to `.tmp`, one atomic rename). The [host disk headroom](agent-state-snapshots.md#host-disk-headroom) is checked before anything is copied; a short disk fails the snapshot like any copy failure and the run rolls back with `cutover_failed`. Delivered gateway rows stay unchanged; stopping a guest does not authorize replay.
4. `AgentManager.start_container(copy with container_id=None, image=<id>, rehydrate=False)`: the replacement receives the current [guest environment](guest-containers.md#guest-environment); no storage materialization or gogcli restore, and MCP/skills/plugins in `openclaw.json` are preserved. The target is the image id captured in step 1. If the daemon no longer has it, the [image check](guest-containers.md#guest-image-before-admission) raises before admission without a pull, and the run rolls back with `cutover_failed`. `start_failed` is reported when the start returns no container, for example after a Docker run failure.
5. Ready = two consecutive in-guest `docker exec python3 /usr/local/bin/bootstrap-agent-container.py check-ready` passes within 120 s: the replacement's current-boot [bootstrap event](guest-containers.md#bootstrap-handshake), then `/readyz` (not Docker liveness, not engine→guest HTTP). The new guest stays `creating` until publication. While it is not ready, the executor also reads the container's state (the inspection of the [resource-pressure sampler](../app/services/agent_resource_pressure_docker.py)): a gateway that exited with status 78 ends the wait at once as `gateway_refused`, see [the schema floor](#one-way-schema-floor).
6. Publish: one transaction compare-and-sets the agent (same old container, setup complete, neither expiry flag nor elapsed expiry timestamp, tenant and creator active) to the new container, pins `openclaw_image_id` and marks the run `succeeded`. A running/idle cutover still requires running/idle at publication; an explicit stopped-agent cutover stops the ready replacement before publication and requires the agent to remain stopped. The agent stays stopped on success. Changed desired state, disabled, deleted or expired agents reject publication. Then the parked container and snapshot are removed (best effort).
7. Any failure, or a run found in `cutover` under the lock (an interrupted worker), rolls back, never forward: remove the new writer (by journaled id and by canonical name if it is not the original), stop the original in case interruption preceded its initial stop, swap the snapshot back (`agent dir → <agent>.rollback-<run8>`, `snapshot → agent dir`; repeating after a crash between the renames is safe), leave delivered gateway rows unchanged in every lane, rename the original back, restore `restart=unless-stopped`, restart it when its recorded status is running/idle with neither `is_expired` nor `setup_pending`, require the same readiness check if restarted (the restart is a new boot with a new event), pin the **old** image, then `failed` with the code (`start_failed`, `not_ready`, `gateway_refused`, `publish_conflict`, `cutover_failed`, `interrupted`). Rollback's restart predicate is not a fresh new-work authorization check. If rollback itself fails: run `failed`/`rollback_failed`, agent status `error`; the executor leaves recovery artifacts in place for inspection.

Readiness uses the shared [read-only host subprocess probe](../app/services/guest_probe.py): the 120-second budget counts probing and polling intervals. Time queued or backing off for a Docker lane slot can extend the wall-clock wait. The remaining budget bounds each local CLI call, and a second success at or after the deadline fails. Timeout terminates and reaps the local CLI; it does not prove the Docker daemon stopped an exec it had already accepted.

Each Docker CLI call in pull, cutover and rollback takes one [Docker lane](../app/services/docker_capacity.py) slot at background priority. A registry pull and inspection of its digest pin take separate slots; a local reference only needs inspection. The replacement start's own calls inherit that priority, and snapshot copies stay on AnyIO's threads. A full queue refuses a CLI call before it runs. Before cutover, a refusal leaves the run `pending`; after success, it leaves the parked guest for the sweep.

Once journaled, individual cutover and rollback calls retry refusals with doubling delays (1 s, capped at 15 s, eight attempts). If cutover exhausts those retries, or a refusal escapes a replacement start that may already have partly run, the executor attempts rollback as `cutover_failed`. If rollback exhausts its retries, the run stays in `cutover` for the next pass to roll back as `interrupted`. A refusal during rollback is not a `rollback_failed` outcome.

A cancelled mutation still waits for its thread under workspace exclusion; reads and probes are abandoned. Interruption can leave a durable `cutover` journal for the next worker's rollback. Killing a probe does not perform that rollback. See the [executor](../app/services/openclaw_update_executor.py) and [snapshot handling](../app/services/openclaw_update_snapshot.py).

Ordinary starts use `agents.openclaw_image_id` when set, else the configured image, when no guest exists. A stopped guest [resumes or is recreated on its own image](guest-containers.md#ownership-and-replacement); that does not count as an image upgrade.

The [orphan sweep](../app/services/agent_orphans.py) honors active upgrades when considering duplicates of an existing agent, protecting parked guests during pending/cutover runs. It can remove missing-agent orphans and qualifying owned duplicates after its label/network/age, lock and fresh-reference checks; existing-agent containers are not exempt indefinitely. See [safe reconciliation](guest-containers.md#reconciliation-and-safe-observations).

Successful-run reconciliation takes that agent's exclusive lock, re-reads the succeeded run and skips agents with a pending or cutover run. It removes only the journaled old container after checking its ownership label and protecting the agent's current container, then drops the full-run-id snapshot. Repeating cleanup is safe. This reconciler skips failed runs, including `rollback_failed`; retained recovery artifacts need operator attention, and separate duplicate cleanup can still apply to a container after the active-run guard clears.

Keep `SECRET_KEY` stable and shared across API/worker processes; it encrypts setup replay keys and other persisted credentials. It is distinct from JWT signing `JWT_SECRET_KEY`. After an accidental change, restore the original key before replay retry. Planned rotation requires an inventory and reviewed/tested re-encryption with the old key or affected-feature credential replacement/reauthentication; there is no automatic dual-key or recovery implementation. Workspace snapshots and upgrade rollback do not recover a lost encryption key. See [encryption keys and credential recovery](guest-containers.md#encryption-keys-and-credential-recovery).

## One-way schema floor

OpenClaw 2026.12.1 migrates a guest's state directory in place at its first boot on it (state database schema 40 to 41, agent database 42 to 43), without making a copy and without a Doctor pass before boot. An 11.x gateway started afterwards on the migrated directory refuses it and exits with status 78. Observed with `arm64-openclaw:2026.11.13` on a copy of the state directory of a 12.1 guest:

```text
Gateway refused startup because 1 OpenClaw database schema(s) are newer than this build. state database /home/node/custom-state/state/openclaw.sqlite uses schema 41; this build supports 40; It was written by OpenClaw 2026.12.1; it is newer than this Gateway (2026.11.13).
```

The guest bootstrap passes the gateway's exit status through, and the engine creates guests with restart policy `unless-stopped`, so a refused guest is a crash loop, not a stopped container: 8 restarts in 44 s in that run. Docker keeps the exit code only while it waits to restart the container (state `restarting`); once the next start is running it reads 0 again.

- **The cutover is the last safe point.** Rollback (step 7) restores the directory copy taken after the old guest stopped (step 3). That copy is dropped once the run succeeds (step 6), so after success there is no safe path back to an 11.x image.
- **The engine refuses an image older than the agent's state.** The agent's state version is `schema_meta.app_version` (row `meta_key = 'primary'`) of `state/openclaw.sqlite`: the value OpenClaw itself prints as "written by OpenClaw <version>", and one both 2026.11.13 and 2026.12.1 rewrite at every boot, so it names the last OpenClaw that opened the state. The engine opens the file read-only. An agent with no state database, one without that row, or one that cannot be read has no state version and nothing is refused on it; the cutover's exit-78 check below and its rollback remain the backstop. An image's version is the output of `openclaw --version` in a one-off, network-less container of its image id, run once per image id for the life of the process ([`openclaw_update_floor.py`](../app/services/openclaw_update_floor.py)). Equal and newer images pass; 2026.11.12 to 2026.12.1 and 2026.12.1 to 2026.12.1 are not refusals.
  - **Upgrade run:** the target's version is read in the pending step, after the pull. Under the exclusive lock, before the run is journaled, an older target fails the run as `downgrade_refused`. Nothing was stopped, renamed, snapshotted or started, so there is no rollback and the agent keeps its guest and pin.
  - **Guest creation:** an ordinary start that has to create the guest (no container exists) checks the image it resolves, the agent's pin or else `MARACLAW_OPENCLAW_IMAGE`, the same way, but only when the agent directory holds a state database. An older image fails the start with the `configuration_failed` start failure code, which the start retry metadata never retries: an operator fixes the pin or the default. Starting, resuming or recreating an existing container on its own image never reads versions, so a start costs no probe.
- **A replacement whose gateway exits 78 fails as `gateway_refused`.** During the readiness wait the executor reads the replacement's container state when a probe fails. Exit status 78 in the `restarting` state ends the wait at once and the run rolls back as for any readiness failure, instead of waiting out the 120 s window as `not_ready`. Any other exit code, or a container Docker shows running, keeps the wait going. The code is seen at the first read that lands in a restart delay, which in a crash loop is seconds to tens of seconds, not instantly.
- **What is not guarded.** An existing container whose image was changed outside the engine, and `docker run` by hand. Re-pinning `agents.openclaw_image_id` in the database only takes effect when a guest is created, where the guest-creation check applies.
- **State snapshots follow the same floor.** A restore refuses a snapshot taken by a newer OpenClaw than the image's ([restore](agent-state-snapshots.md#restore)): a snapshot from a 12.1 guest is refused by an 11.x image, its `.held` marker is written and the start goes on fresh, without that state. A snapshot from an 11.x guest restores onto a 12.1 image, and the first boot migrates it.

## Changing the default image

`MARACLAW_OPENCLAW_IMAGE` is the image of every guest the engine creates for an agent with no pin (`agents.openclaw_image_id` NULL). It does not touch a guest that already exists: an ordinary start reuses a running guest, and resumes a stopped one or recreates it on that container's own image ([`guest_start._restart_image`](../app/services/guest_start.py)). The new default applies at the next start that has to create a guest: a container removed outside the engine, a Docker reset, a new host, [`POST /agents/{id}/start-new-container`](guest-containers.md#lost-guest-recovery). If the new default runs a newer OpenClaw, that first boot migrates the agent's state in place and one way (see [the schema floor](#one-way-schema-floor)), with no cutover snapshot and no rollback. If it runs an older OpenClaw than the one that last wrote the agent's state, the start is refused with `configuration_failed` before any container exists, so reverting the default never reaches an agent that has run on a newer image. A successful upgrade run pins the agent to the immutable id of the target image, so later default changes never reach it.

Roll a new default out through the upgrade flow:

1. Prepare the image on every worker's Docker daemon ([image preparation](#image-preparation-and-retry)); a missing local image fails the upgrade with `pull_failed` and leaves the old guest untouched.
2. Set `MARACLAW_OPENCLAW_IMAGE` for the API and the worker and restart both. The engine and the image are a matched pair.
3. Rehearse on one agent: `POST /admin/openclaw-updates`, then `POST /agents/{id}/openclaw-update` for that agent. Then let the remaining agents upgrade through the same notice.

Until an agent's upgrade succeeds, an unpinned agent whose guest has to be created is exposed to the unguarded in-place migration above, because only a downgrade is refused. This read-only query lists the agents that have no pin:

```sql
SELECT id, name, tenant_id, status, container_id, created_at
FROM agents
WHERE agent_type = 'openclaw' AND openclaw_image_id IS NULL
ORDER BY tenant_id NULLS FIRST, created_at;
```

## Known limits

Cleanup after success is best effort, with reconciliation retrying recent succeeded runs; artifacts outside the 30-day lookback need operator attention. Large workspaces make the snapshot copy slow. A turn that passed the gate just before a run may still rewrite `openclaw.json` (atomic replace of a regenerated file); rollback can revert it and the next turn regenerates it. Multiple workers serialize on the flock; one worker processes runs sequentially.
