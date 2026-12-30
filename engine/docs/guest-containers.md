# Guest Container Operations

This describes the implemented engine policy, not live-host validation or a
capacity recommendation. It never changes a running guest's limits (a stopped
guest gets its current [limits](#guest-limits) when it resumes) and does not
restart arbitrary idle or stopped agents; the automatic starts are a new agent's
first, queued when its required setup succeeds, and the one-time restart of an idle
running guest that must import a shared Grok or ChatGPT login (see "A connect or
assignment restarts idle guests once" below). Runtime recovery uses durable
start intent and deletion cleanup; setup has separate worker-owned queues described
below. Deployment admission is not documented here.

## Ownership And Replacement

[Identity checks](../app/services/guest_identity.py) use the canonical name
`maraclaw-agent-<full-agent-UUID>` and require the exact full UUID in the
`maraclaw.agent_id` Docker label. Names alone do not prove ownership. Before
stop/remove, the engine inspects the recorded container reference, then the
canonical name unless the recorded container already carries it. If either
resolves to a container without the matching label, the operation fails before
destructive work. Mutations use inspected container IDs, not a name-prefix match.

A legacy `maraclaw-agent-<first-eight-UUID-characters>` guest is also eligible for
cleanup/replacement only when its label proves ownership. An unrelated legacy
name is ignored unless it is the recorded reference, in which case the same
ownership refusal applies. Existing legacy guests are not renamed or replaced
merely by deploying the engine.

An ordinary [start](../app/services/guest_start.py) means **ensure running**, not
replace. A single owned running guest is reused without rewriting its workspace,
configuration or credentials. An owned `exited` or `created` guest is started in
place, after its limits are brought to the current [target](#guest-limits), unless its
container layer alone blocks the [workspace disk quota](#workspace-disk-quota) or it
is missing an engine-managed [environment variable](#guest-environment) or holds a gateway
key that was replaced. In those cases the engine can recreate it on the same image. These paths require application readiness before publishing `running`:
two consecutive successful [bootstrap-aware probes](#bootstrap-handshake) within
a 240-second bound. Conflicting ownership, multiple owned guests or an
unresumable state fail rather than replacing a guest. A guest in Docker state `restarting` is on its
way back, so it fails as `readiness_failed` and the start retries on its schedule; paused, dead and other states
park the start (`configuration_failed`, `next_retry_at` null) until an operator acts.
If none exists, the engine prepares and creates one, then checks readiness.
A guest that passes readiness also has the `*.convergence` copies OpenClaw 2026.12.6, 2026.12.7 and 2026.12.8 left in its state directory removed before `running` is published ([why that is safe](openclaw-updates.md#one-way-schema-floor)).
`POST /api/agents/{agent_id}/start` waits for none of this. It answers **202** with the `AgentOut` as it was before
the start (status unchanged, for example `stopped`) once the start operation is committed or joined, and the start
then runs as a tracked route background task in the same process
([`run_start_operation`](../app/services/agent_start_reconciler.py), interactive Docker priority). The task takes the
per-agent lock itself after the request released it, and the shutdown drain stops it first. The 202 body carries no
operation: clients follow the start state of the [lifecycle](#recorded-lifecycle-state) read
(`GET /api/agents/{id}/lifecycle`, managers only), which also reports a failure. Measured with the engine as a host
process (uvicorn 0.55.0) and the 2026.12.1 guest image: the POST answered in 0.026 to 0.039 s and `running` was
published about 10 s later. `POST .../start-new-container` is asynchronous too: it answers **202** with the
`AgentOut` as it was once its tracked background task holds the per-agent lock, has passed the refusals and
has begun, or joined, the start operation. The route waits at most 10 s for that (`HANDSHAKE_WAIT_SECONDS`) and otherwise answers 503
`guest_start_unavailable`; a task that has not reached the begin step by then begins nothing, and one already
inside it goes on without the request. The snapshot, the pin clear and the start run in that task, so no request
waits for readiness and the web clients' 90 s and Caddy's 120 s limits no longer bound any start route; a client
that gives up earlier does not stop the start, which keeps running on the server.

New and replacement guests bind the existing host agent directory at
`/home/node/custom-state`, with `OPENCLAW_STATE_DIR` pointing there and
`OPENCLAW_CONFIG_PATH=/home/node/custom-state/openclaw.json`. `HOME` and
`OPENCLAW_HOME` remain `/home/node`. This leaves image-installed
`/home/node/.openclaw/skills` visible; generated `skills.load.extraDirs` includes
that directory and retains custom roots. Roots beneath either guest state path
use `${OPENCLAW_STATE_DIR}` so existing custom skills remain reachable after
replacement or rollback. Host state paths and data do not move.
The workspace uses `${OPENCLAW_STATE_DIR}/workspace`. Native turns run the engine's
staged `.maraclaw-rpc.mjs` inside the owned guest at `/home/node/custom-state`,
using its adjacent Gateway token and a unique mode-0600 per-turn payload.

Ordinary starts refuse a guest mounted at `/home/node/.openclaw` with
HTTP 409 `guest_recreation_required` requesting explicit recreation through the
[OpenClaw update workflow](openclaw-updates.md#http-contract). That workflow needs a
notice without a successful run for the agent; a platform admin must publish a new
notice if none is usable. Ordinary starts neither reuse the skill-masking layout
nor delete or recreate it.
The update workflow snapshots the same host directory and retains its existing
rollback behavior; merely restarting the old container cannot change its mounts.
Explicit updates also accept stopped agents with an existing container: the new
guest is checked for readiness, then stopped before publication. The agent stays
stopped on success, and rollback restores the original without starting it.

Explicit [replacement](../app/services/agent_manager.py) remains a separate path;
OpenClaw upgrades call `start_container(..., rehydrate=False)`. Replacement
resolves models and rehearses config/native-file generation in a temporary tree
before admission and ownership checks. Only after all owned old guests stop and
are removed does it materialize storage and apply workspace/config/auth writes.
Local storage files that are already their own materialization source are left
untouched, including SQLite databases and their WAL/SHM files. The new guest is
recorded `creating`; its readiness owner (ordinary start or upgrade) publishes
the final runtime state. Preparation, image, admission and ownership refusal leave the
old guest's files untouched. Writes after cutover are **not transactional or
rolled back**; a failure then clears the removed runtime and reports
`runtime_failed`. Remote hydration holds admission until creation finishes,
including first creation with no old guest; upgrades skip workspace rehydration.
Preparation is no guarantee that Docker creation succeeds; the guest image is
checked separately, [before admission](#guest-image-before-admission).
Replacement is not atomic; failure after removal can leave no guest.

### Guest Environment

New guests and image upgrades use the same [engine-managed environment](../app/services/guest_environment.py).
Add future guest variables there, not in individual start or upgrade paths.
This includes `PRIMARY_WORKSPACE_ID` from the agent row: PostgreSQL assigns the
20-character UUID abbreviation once, including existing rows on
[bootstrap upgrade](../app/scripts/AGENTS.md#supported-legacy-upgrades).

Use the engine's **Stop**, then **Start**, to pick up missing variables without
changing the image. Docker cannot change a created container's environment.
If a stopped guest is missing a managed key and has the expected writable host state
bind, the engine recreates it with the current environment and reuses that directory.
An environment-only recreation does not restore files from storage, so it keeps local
edits and still applies the saved MCP configuration. Quota recovery remains unchanged.
A replaced gateway key does the same, so a key a manager regenerated reaches the guest at its
next Stop and Start. Other values that changed, variables that were removed, and image-only
defaults do not trigger replacement. Files outside the mounted state directory are not carried over. A running
guest is never replaced by Start, and a Docker restart outside the engine does not apply
this check. A legacy guest whose state mount masks skills still requires an explicit update.

For OAuth subscription models (SuperGrok and ChatGPT), the engine hands off
access tokens, never refresh tokens (`refresh` is empty in both files), for the
profiles the guest's canonical store lacks or holds stale, through
the retired `auth-profiles.json` and `oauth.json` files, and only while no gateway
runs on that state directory: OpenClaw 2026.12.3 refuses the whole auth store
(`AUTH_PROFILE_MIGRATION_REQUIRED`, every provider) when the files appear beside a
running gateway, and `openclaw doctor --fix` cannot run beside one. So
`write_guest_config` (claims, the company push, restore, transfer cleanup) never
writes them; they exist only at creation and at a resume. If a selected
subscription row holds a login the guest's store lacks or holds stale, a one-shot
`openclaw doctor --fix --non-interactive` migrates the credentials before
`openclaw gateway` starts at creation; files left over without such a login are deleted
and no doctor runs. The canonical store in
`state/openclaw.sqlite` is OpenClaw-owned; the engine never writes it, except that the
company transfer's credential scrub deletes the logins in it (see
[Databases](#what-a-guest-put-in-the-engines-way)), and that a login import removes the
stale profiles it is about to replace (below).

**Login import at start.** When a stopped guest resumes (`guest_start.py`, inside
aggregate admission and before `docker start`), the engine checks, without refreshing a
token or calling Docker, whether a selected Grok or ChatGPT row holds a login that the
guest's `authProfiles.store` lacks or holds stale, or whether hand-off files are left behind (an earlier
engine wrote them to a running guest, whose Gateway then refused every turn). A stored
login is stale when its access token differs from the row's (compared in constant time) or
it still keeps a refresh token: guests hold access tokens only and the engine alone renews
them. If one is pending the engine
refreshes the rows' tokens and writes the files for the pending profiles only. The doctor runs
only while a selected row holds a login the store lacks or holds stale: when none is pending, the
leftover files are deleted and no doctor runs, so a leftover file is never imported as a login
(OpenClaw refuses the files only while the canonical store holds no credentials, and a
guest started without them is fine). The doctor never replaces a stored profile, so the
engine first removes just the stale profiles from the `authProfiles.store` row of
`state/openclaw.sqlite` (one write transaction with a short lock wait and a new
`updated_at_ms`, no VACUUM; other profiles, keys and rows are untouched). It refuses a
symlinked database or sidecar and does not trust the database's schema; a store that cannot be edited (those refusals, a locked database, a store
that is not a JSON object with a `profiles` object, one nested too deeply to parse) fails the
import before the doctor runs and leaves the store untouched. A state database that has no
`config_machine_state` table has nothing to edit: the import goes on to the doctor as for a state with no
store row. Then it runs the one-shot
doctor with the guest's own image (the image its creation tag names now, when that image
id is gone because the tag was rebuilt; the engine trusts a tag to name one OpenClaw
release), state mount, environment and limits, and
checks the store by content: every pending provider must hold the staged access token and
no refresh token. A doctor that fails (a Docker error, a
timeout) is force-removed first; once nothing of that name is left, and also when it
leaves a login missing or stale, the engine puts back the profiles it removed (never over
one the doctor imported), removes both files, logs an error without secrets (the
exception type and, for a Docker CLI failure, its exit code; never its command or output)
and starts the guest anyway, with the login it had (without it when putting it back fails too,
which is logged), so its API-key models keep working. Other
failures fail the start attempt instead, which the reconciler retries: a busy Docker lane,
a database error, a Docker error while the engine checks which image the doctor runs
from, a busy config lane at the check before the import or at the cleanup after it, and
a failed doctor that cannot be removed (next paragraph).
`OPENCLAW_DOCKER_CLI_TIMEOUT_SECONDS` bounds the doctor (about 30 seconds on a fresh
state); raise it when the doctor times out on a large state directory. The doctor runs on
Docker's default network. With no network at all (`--network none`) a doctor that imported
two staged logins took about 234 seconds on both 2026.12.6 and 2026.12.7, against 12 to 15
seconds on a fresh state with the default network and 14 to 28 seconds with no network and
no logins (lab, 2026-12-10; the import with a network, and a default network without
outbound access, were not measured), so a worker whose doctor cannot reach the provider
endpoints may need a deadline above that. On 2026-12-11 the same doctor on a fresh state
with no logins and no model row (the engine then writes the default model
`openai/gpt-6.2-sol`) took 153 to 183 seconds with the default network and 229 to 232
seconds with no network, on both 2026.12.7 and 2026.12.8, and 169 (2026.12.7) and 174
(2026.12.8) seconds with the default network when the config also held an `OPENAI_API_KEY`.
Its output reported `Installed missing configured plugin "codex" from
@openclaw/codex@<version>` with a network and, with none, `Failed to install missing
configured plugin "codex"` after an `EAI_AGAIN` error from `registry.npmjs.org`; every one
of those runs exited 0 and exceeded the 120 second default. On a fresh state whose config
named a `custom` model the doctor took 17 (2026.12.7) and 19 (2026.12.8) seconds with the
default network and 15 seconds with no network (2026.12.8), and installed no plugin (lab,
2026-12-11, Docker Desktop on macOS, one to four runs per image and network, one container
at a time, the engine's memory and CPU limits; the host's load average was 3.5 to 7.2 with a
second lab on the same Docker daemon during the first eight no-model runs and 2.65 to 5.57
with nothing else running on the daemon during the rest; the key in the config was written
by hand, the lab did not isolate which difference between the two states or which part of
the doctor accounts for the extra time, and a state with a ChatGPT-subscription login was
not measured), so a guest whose config names `openai/gpt-6.2-sol` with no provider entry
(what the engine writes with no model row) may need `OPENCLAW_DOCKER_CLI_TIMEOUT_SECONDS`
above the default. A start whose
operation was stopped before the doctor ran, or while it ran, removes the files again, puts
back what it removed from the store and never starts the guest. A start that is cancelled
while the stale profiles are being removed or while the doctor runs does the same before the
cancellation propagates: the thread that removes the profiles records what it took out in a
dict its caller owns, so a cancelled caller still knows it, and the restore and the removal of
the files run shielded from the cancellation, so the previous login is back and no file is left
even when the config lane has to be waited for.

**The doctor container.** The doctor runs under the fixed name
`maraclaw-oauth-doctor-<agent id>` with its own label key,
`maraclaw.oauth-doctor.agent_id`, never `maraclaw.agent_id`: that label marks the agent's
guest for the ownership check, the orphan sweep and the start reconciler. A CLI that ends
early (a timeout, a lost daemon connection, a kill) stops only the local `docker run`, and
the container would go on running `doctor --fix` on the state, so the engine force-removes
any container of that name before each run and again after any failed run. A removal that
fails fails the start with `runtime_failed` and no guest starts beside a doctor that may
still be running. A doctor left by an engine process that died is removed by the next
doctor run of that agent. Creation (`replace_container`) runs the same import (stale
profiles out, doctor, check by content, restore on failure), only while a selected login is
missing or stale, and removes any hand-off file once it returns or, without such a login,
instead of running it. After a failed doctor (a Docker error or a timeout) the removed
profiles are back and the creation goes on with the login the guest had, files removed, when
the guest stored a login for every provider the import was to replace: an OpenClaw upgrade
(`rehydrate=False`) of a guest that has its login keeps going, as it did before logins were
replaced. When one of those providers had no stored login (an absent login) the failed doctor
still fails the creation, with the profiles removed for the others back, and the files wait
for the next start, which imports the login or deletes them. A doctor that cannot be proven
gone, a stopped start, a cancellation and a restore that fails too (the gateway would start
without the login the guest had) fail the creation in every case, after the restore. A
creation whose import the check does not confirm is logged and goes on with the login the
guest had.

**A connect or assignment restarts idle guests once.** A running guest cannot import, so
after a company model push (a subscription connect or assignment, or any other company
model change) the engine restarts each running, idle guest of that company that needs an
import (`openclaw_login_import.py`), one at a time. For each it takes the exclusive
workspace lock, re-checks, asks Docker about the container the row points to (only a
`running` or `restarting` one is restarted, so a crash-looping guest is still repaired),
begins a start operation, stops only the container (the agent
row keeps `running`; `stop_agent_guest` is not used, so personal WhatsApp and Zalo
connections stay), releases the lock and runs the start at background priority; its resume
performs the import, on the same container unless that start has to recreate the guest
(a writable-layer quota block, a missing engine-managed key or a replaced gateway key), which gives it a new
container id. While the container is stopped a
claim gets `guest_unavailable` and is released to `pending` with its backoff, and the
pending start operation keeps the runtime-loss notice away. A busy guest (a turn, claim,
upgrade or transfer cleanup holds it) is retried every 60 seconds for 15 minutes inside the
same task, then left for the next company model push or its next start; the renewal
loop's own waves (`wait_for_busy=False`) never wait: a busy guest counts as left busy at
once, and the loop pushes the company again on its next pass. A guest whose
import failed (its start did not settle, which the start reconciler retries, or the login
is still stale after it) is not stopped again for the same login for 15 minutes, twice as
long after each further failure up to 4 hours (in process, no setting): the hold is keyed by the selected providers with a digest of each
access token, never logged, so a renewed token is tried at once. A company has one wave at
a time in a process (a second one does nothing), and the guests of all companies share one
restart at a time (a lock per event loop; the busy waits are outside it). The summary line
counts the restarted, failed, skipped, errored, held-back and left-busy guests. A guest
that an error leaves with its old login (an expected fault that is not a busy guest, an
unexpected exception, or a container Docker cannot be asked about) is logged and counted
as errored, not skipped, because no start is coming to import its login and the wave is
not settled; the guests after it are still restarted; once the engine began to shut down
no further guest is stopped, because a
start that yields leaves its guest stopped until the next process resumes it. A restart ends
whatever the guest ran on its own, such as cron jobs and sub-agent runs. Stopped,
setup-pending, expired and ineligible agents are not restarted: a stopped guest imports at
its next start. Neither is an agent whose row says `running` but whose container is
missing, `exited` or `created`: a start would create the missing container or bring up
the stopped one, which nobody asked for, so it too imports at its next start. A wave
restarts the guests of a company one at a time, a minute or more each, so a company of
N guests needs N minutes or more. This is the one admin-triggered exception to "the
engine does not restart arbitrary idle
agents".

### What A Guest Put In The Engine's Way

A guest can write in its whole state directory, so an agent can remove, replace or link what
the engine keeps there. The engine never follows such a link, since it may lead into another
agent's directory, and it does not let one block the agent:

- **Files only the engine writes** (`openclaw.json`, the login hand-off files,
  `.openclaw-gateway-token`, `.maraclaw-gateway-key`, `.maraclaw-rpc.mjs`). The next write
  removes a link. A folder there is moved aside to `.maraclaw-displaced-<id>-<name>` in the
  same directory, where the agent can still read or delete it. A replaced `openclaw.json` also
  gets the saved MCP servers back.
- **An `openclaw.json` the engine cannot read**: broken or empty JSON, comments, a number that is
  not finite, a section of another shape than OpenClaw's, or more than 16 MiB. Every start reads
  that file, so at the next start or upgrade it is moved aside like the folder above, and the
  guest gets a new one with the saved MCP servers. What else the agent had set there waits in the
  moved file. A company transfer removes it, since it can hold keys. A file the disk fails to read
  stays, and the start is tried again.
- **Folders** (`workspace`, `.openclaw`, `credentials`, `agents`, `agents/main`,
  `agents/main/agent`, `state`, `gogcli`, `gogcli/data`). They are put back only at the next start,
  resume or company transfer, while no guest runs. A folder the agent had moved elsewhere in its own
  directory, leaving a link to it, is moved back with its contents. Any other link is removed. What
  a link leads to can be inside the guest's container, though, so while the stopped container still
  exists (a resume, a recreation, an upgrade) the engine first copies that folder back into the
  agent's directory with `docker cp`, which follows up to 40 links on the way, like the guest. The
  copy may take 3 GiB, 500,000 entries and 5 minutes, unpacking it 5 minutes more, and both must
  leave the host its [disk headroom](agent-state-snapshots.md#host-disk-headroom). No folder in it
  may have a path of 3,840 bytes or more, because Docker leaves out a file whose path has 4,096 and
  does not say so. When a copy fails, the engine logs `[GuestFolders] could not bring`, or `could
  not clear` when the disk fails right after it, and what happens next depends on the container. A
  resumed one keeps the folder, and the link stays; the start fails only when the disk fails at the
  agent's own directory. An upgrade rolls back (`cutover_failed`), so nothing is lost with the old
  container. A recreation has to remove the container, so it only waits for what can pass: with a
  full or failing disk, or a failing Docker, the start fails and is tried again (`runtime_failed`).
  A folder over a limit comes back as far as it fits, always with the agent's databases unless one
  file of them is over the limit itself; the log then says `brought only a part of`, and the rest is
  gone with the container. A folder about which Docker says nothing for 5 minutes, such as one with
  a great many sockets, counts as over the limit, and Docker may refuse the next start or two until
  it is done with that folder. A database file about which it says nothing does not count so: the
  start is tried again. A folder can be lost when its link leads through the container and back
  through another folder of this list. A link to the container's whole file system is only logged. A
  file is moved aside like the folder above. When a file or a link out of the directory had taken
  the place of `workspace` in S3 mode, the [mirror](workspace-mirror.md) restores the files from
  storage instead of deleting them there.
- **Rights.** The guest runs as the engine's user, so it can take the engine's rights on its own
  files away. At the next start, upgrade or company transfer the engine gets them back on the
  folders above, on `openclaw.json` and on both databases.
- **Databases.** A company transfer deletes the logins in the agent's two databases: OpenClaw's own
  login tables, and the MCP logins except those at servers that stay in `openclaw.json`. The user
  signs in again at a server that only a plugin declares, or whose address has a variable that only
  the old container knew. A free transfer deletes all MCP logins and OpenClaw's secret store as
  well. A [copy of a key](company-admissions.md#copies-of-the-companys-keys) in any other row, such
  as a chat in which the agent quoted one, is replaced, also in the search index, in the long events
  that OpenClaw compresses and in its archived sessions. One of more than 1 GiB of text cannot be
  looked through, so it is removed, and the log says so. When a database is damaged or altered so
  that this cannot be done, or its pages lead to each other without end, the engine writes it anew
  with everything that can still be read, except the logins. That may take a minute, and for a large
  database as much longer as a slow disk needs. It also takes free space of twice the size of the
  database; without that the cleanup is tried again later. The log names the database, how many of
  its tables lost rows and how many indexes, views, triggers and virtual tables were left out. A
  view with the name of a login table always is. All this runs in a process of its own, which the
  engine ends when it takes too long. It can need 1.7 GiB of memory, for archived sessions near
  OpenClaw's limit of 256 MB. After the first such end the database is written anew without its
  indexes, which OpenClaw makes again when it starts. After the second one it is removed, and so is
  one with nothing readable in it or one in which a login is still found. Everywhere else the engine
  reads only the tables it needs, and runs nothing that the agent wrote into the database: no
  function, trigger, check or view. It gives up on a database after 30 seconds, or a minute when the
  agent drew out the step that SQLite is in, and gives SQLite at most 512 MiB of memory for all
  agents together. A database that takes more, whose tables need such a function to be read, or that
  has any table or index defined in more than 12 KiB of SQL (OpenClaw's longest has 5), is
  unreadable to it.
- **The gateway key.** The database holds only its hash, so a lost key comes back from the
  environment of the stopped container. When that container is gone or holds another key, the
  start mints a new one and the old one stops working, as after
  `POST /api/agents/{id}/api-key`. An agent that has no key, because a company transfer took it,
  gets none.

An [upgrade](openclaw-updates.md) puts folders and secrets back as a resume does, once it has
stopped the old container and before it copies the state.

### Guest Image Before Admission

After preparation succeeds, and before aggregate admission, the ownership check and
any stop or remove of the old guest, the engine checks that the guest image exists on
the Docker daemon ([image check](../app/services/guest_image.py), called from
`AgentManager.replace_container`). A present image needs nothing more. A missing one
is handled by the form of its reference, the same rule
[upgrades](openclaw-updates.md#image-preparation-and-retry) apply:

| Missing reference | Outcome |
|---|---|
| Bare name without a digest or repository slash (for example `arm64-openclaw:2026.12.23`), or an image ID such as `sha256:...` | Local-only, never pulled. The start fails with a preflight error, code `runtime_failed`. The operator must build the image on that Docker daemon |
| Namespaced/registry or digest-pinned reference | Pulled once, bounded by `OPENCLAW_GUEST_IMAGE_PULL_TIMEOUT_SECONDS`. A failed or timed-out pull fails the start with `runtime_failed` |

A refusal is logged as a warning with the image reference and its cause. A Docker
error, an expired CLI deadline or a malformed image inspection answer during the
check is logged the same way and is also reported as `runtime_failed`.

Each of these failures happens before anything destructive runs, so the old guest,
its recorded container ID and port, and the workspace are untouched. The pull holds
only the per-agent flock, never the shared `_guest_admission` lock, so one slow pull
cannot block other agents' starts. Container creation then runs with Docker's pull
policy `never`, so `docker run` cannot start an implicit pull inside the admission
lock. If the image is deleted between the check and creation, creation fails as a
normal Docker run failure.

### Readiness Deadlines And Cancellation

Ordinary starts and [upgrades](openclaw-updates.md) share a
[read-only probe runner](../app/services/guest_probe.py). It runs the image helper's
`check-ready` through a local Docker CLI subprocess, preserving the installed
client's Docker executable/global arguments and inherited environment; only exit 0
is ready. An ordinary start gives each probe subprocess at most 10 seconds, cut to
the remaining readiness deadline; the upgrade executor gives it the remaining
deadline. Sleeps are capped to that remainder, and even a second successful probe at
or after the deadline is rejected.

Readiness is decided only by the guest's own check: two consecutive successful
probes inside the 240-second deadline. Docker state can only end the wait early; it
never grants readiness. After each failed probe that leaves time before the
deadline, the engine reads the container's Docker state
([readiness loop](../app/services/guest_readiness.py)). That normally
costs one `docker container inspect`. The SDK's handle caches its inspection for 10
ms, so a slow read can inspect again, inside the same bound. The observation deadline
is absolute. It is fixed before the work is handed to a lane thread, at most 5
seconds ahead and never past the readiness deadline, so a late lane thread cannot
extend it. If no lane thread is free before the readiness deadline, the inspect is
skipped. The engine also stops waiting for an inspect that is still running at the
readiness deadline.

The wait ends at once, as a readiness failure, when the container is gone, when it is
`exited` or `dead` and not restarting, or when its restart count is more than 2 above
the count seen by the first inspect that succeeds (a crash loop under the
`unless-stopped` restart policy). That first inspect comes after the first failed
probe, so earlier restarts are not counted. If the inspect fails or times out,
readiness keeps polling. What the caller does on a readiness failure is unchanged: a
newly created guest is stopped, and an existing resumed guest is left as is. The
upgrade executor has its own readiness loop and does not use this early exit.

Every guest stop the engine sends (start replacement, user stop, orphan sweep,
deletion cleanup, upgrade) gives the guest `GUEST_STOP_TIMEOUT_SECONDS` (30 s,
[guest identity](../app/services/guest_identity.py)) between SIGTERM and SIGKILL, and
new guests are created with the same `stop_timeout`, so a daemon shutdown or a manual
`docker stop` honours it too. The window stays above the image bootstrap's 20 s
gateway grace: a gateway killed while it holds its ownership lock leaves the lock
behind. OpenClaw 2026.12.1 does not refuse the next guest on the same state for it: a
replacement takes the lock over once the old owner has missed more than 90 s of heartbeat
renewal, about 95 s in all, and only an old owner that keeps renewing still fails the
start after about 95 s. The image clears the lock a gateway killed in the same container
left behind before it starts the next gateway. The image's bootstrap gives the gateway 180 s from
spawn (`OPENCLAW_BOOTSTRAP_TIMEOUT_SECONDS=180` in the guest image project's `Dockerfile.openclaw`; the
bootstrap default without the variable is 120 s) and exits 124 when the budget runs out, after which Docker
restarts the container. The engine's 240 s readiness window stays 60 s above that budget, so one exit-124
restart still fits. Measured on 2 GiB guests on Docker Desktop (macOS) with OpenClaw 2026.12.1: a replacement
container that starts right after its old guest was SIGKILLed logs `gateway lease: skipped:foreign-holder`,
then `waiting for the previous Gateway to stop`, and was ready after 93.1, 93.8 and 96.5 s under the 180 s
budget (three of three, none exited 124). Under the former 120 s budget the same case was ready after 110,
115 and 192 s, the last one only after an exit-124 restart (the second start does not wait). Cold starts
took 14.5 to 16.8 s. Stops took 1 to 10 s, a replacement after a graceful stop was ready in
35 to 68 s, and a gateway that crashed inside its own container restarted in place and was ready in
23 to 35 s. `docker kill` does not trigger the restart policy. A start that outlasts the readiness
window ends as `readiness_failed` (the created guest is stopped and the agent shows an error); the next start
finds the old heartbeat stale and is quick.
Guests created before this change keep Docker's 10 s default for stops the engine
does not send.

Guest start, stop, admission, the image check, readiness, the metrics container
status and every background Docker sweep (start reconciler,
deletion and transfer cleanup, orphan sweep, resource-pressure and workspace-quota
sampling, the admin runtime and tier-change observations) run their Docker CLI calls
on the guest Docker lane
([docker_capacity.py](../app/services/docker_capacity.py)): `DOCKER_LANE_THREADS`
threads (default 16) per event loop, apart from the thread pool the rest of the engine
borrows, so a stalled daemon delays only guest Docker work. Each call holds one thread
until it returns, and readiness holds one only while a probe attempt runs, never
while it waits for the next attempt. Calls beyond the threads queue, interactive
work (user start and stop, the recovery's checks before its 202) ahead of background
work, and each priority queues at most
`DOCKER_LANE_QUEUE_LIMIT` calls (default 256). A call arriving at a full queue gets
`DockerBusyError`: an HTTP route that waits for the lane (`/stop`, and the guest and image
checks `/start-new-container` makes at interactive priority before it answers 202)
answers 503 with `Retry-After`, a start refused this way stays pending and is retried by
the start reconciler under the `capacity_exceeded` code (a requested `/start` runs in the
background and answers no error; a recovery start refused after its 202 is recorded the
same way), a stop refused this way changes nothing and can be
retried, and a background loop skips that pass. A caller cancelled while queued leaves without
running its call. When the waiting start is cancelled, or its operation is stopped while a probe runs (checked
every 2 seconds during the probe as well as before it), ordinary readiness returns
at once and kills the probe's CLI, which its lane thread reaps.

A host timeout terminates and reaps the local CLI process. It does **not** prove
that the Docker daemon cancelled or rolled back an exec it already accepted.
These are read-only probes, not a mechanism for cancelling mutations. Start/stop
and start-recovery work use [cancellation draining](../app/services/agent_setup_lock.py)
under workspace exclusion: cancellation waits for owned mutable work to finish
before releasing the lock. Upgrade interruption uses its durable journal and
rollback path; a probe timeout alone is not a daemon rollback guarantee.

### Bootstrap Handshake

The guest image must provide executable `/usr/local/bin/bootstrap-agent-container.py`
and, once bootstrap finishes, write `/tmp/maraclaw-bootstrap/AgentBootstrapCompleted.json`, event version 3:
`{"version":3,"event":"AgentBootstrapCompleted","boot_id":<Linux boot id>,"pid1_start_ticks":"<field 22 of /proc/1/stat>","gateway_port":<port>,"gateway_pid":<pid>,"gateway_start_ticks":"<field 22 of /proc/<gateway_pid>/stat>"}`.
The event belongs to one guest lifetime and one live gateway run, so a stop/start of the
same container, or a gateway process that is gone, makes the earlier event stale. A
version 1 event, or any event without exactly these keys, is refused: the engine and the
image are a matched pair and the helper has no fallback to the old shape. The helper
validates the event before acting:

- `check-ready`: current event first (it must name a live gateway run of this guest
  lifetime), then `/readyz` on the recorded port, which must be answered by that run; exit 0
  only if both pass.
- `exec -- <argv>`: current-boot event immediately before `os.exec` of `argv`; the
  action's own exit status is unchanged.

A missing, stale or malformed event makes the helper exit 75 and print
`bootstrap-agent-container: bootstrap pending: <reason>` to stderr. Because
`exec --` keeps the action's own exit status, exit 75 alone proves nothing; the
engine treats only exit 75 together with that stderr line as a refusal. The
engine's [argv shapes](../app/services/guest_bootstrap.py) are its only readiness
and gateway contact: probes use `check-ready`; native turns use
`exec -- node /home/node/custom-state/.maraclaw-rpc.mjs <payload-path>`. The adapter
then uses token-authenticated protocol 4 WebSocket RPC on guest loopback. There is
no retry over host HTTP or another transport, and the engine never starts the
gateway: the image helper owns it. An image without the helper never becomes ready.

A positively identified bootstrap refusal, other proven pre-submission refusal
or explicit request rejection releases only the exact claim back to pending using
its `delivered_at` compare-and-set. Accepted or uncertain execution retains
`delivered` in every lane, including when the action itself exits 75. The pending
dispatch reconciler never requeues delivered work by age or after an upgrade.
Cancellation drains and reaps the local Docker CLI before removing the payload
or releasing workspace exclusion, even under repeated cancellation. This does
not prove cancellation of a detached Gateway run or exactly-once execution.

Native file preparation runs under the existing workspace exclusion before the
guest-config fingerprint fast return. It stages the adapter, quarantines reserved
`.maraclaw-poll.mjs`, `.maraclaw-wake.mjs`, wake payloads and the old hooks token,
and moves `workspace/skills/maraclaw-sync` outside loaded skills into
`.maraclaw-retired-sync-*`, preserving modified skill contents. Only the exact
former generated `BOOTSTRAP.md` is replaced with neutral SOUL/IDENTITY guidance;
user, template and empty variants remain unchanged. Directory and artifact opens
refuse symlinks; what the guest put at the adapter itself is [cleared away](#what-a-guest-put-in-the-engines-way). Regenerated config omits the old hooks and model-poll heartbeat;
the Gateway token/API key, OAuth profiles, Tavily configuration and guest-owned
MCP/skill/plugin resources keep their independent lifecycle. No sibling guest
image change is required for this transport retirement.

## Guest Limits

[`resolve_guest_limits`](../app/services/guest_limits.py) picks one target per agent:

- An ordinary agent in an organization gets its tier's limits. Every organization has
  a tier (`tenants.tier`, set when it is created). The numbers live only in
  [`organization_plan.py`](../app/records/organization_plan.py).
- System agents and agents without an organization have no tier of their own, and a
  system agent is not governed by its system organization's tier. They get the Pro
  tier's memory, CPUs and PIDs and set no CPU shares, so Docker's default weight of
  1024 applies.

| Tier | Memory (and memory+swap) | CPUs | CPU shares | PIDs | Workspace disk |
|---|---:|---:|---:|---:|---:|
| Pro | 2 GiB | 1.5 | 1024 | 512 | 3 GiB |
| Max | 3 GiB | 2.0 | 1536 | 768 | 5 GiB |
| Ultra | 4 GiB | 3.0 | 2048 | 1024 | 8 GiB |

The workspace disk column is not a Docker limit; see
[Workspace Disk Quota](#workspace-disk-quota). There are no per-guest default
settings and nothing to configure per guest; older per-guest limit settings left in an
operator's `.env` are ignored. The one related setting is
`OPENCLAW_GUEST_AGGREGATE_MEMORY_LIMIT_BYTES` ([settings](../app/config.py),
[env template](../.env.example)). It defaults to `0` (disabled); otherwise it must be at
least the largest tier's 4 GiB, and settings validation rejects anything lower.

Docker creation sets both `memory` and `memory_swap` to the target memory. Since
`memory_swap` is the combined memory-plus-swap ceiling, equal values request no
additional swap allowance. CPU and PID limits are also passed on creation, and so are
CPU shares when the target has them.

A new guest also gets a log bound, `OPENCLAW_GUEST_LOG_MAX_SIZE` (default `10m`) and
`OPENCLAW_GUEST_LOG_MAX_FILE` (default `3`), because Docker's json-file driver never
rotates. It is passed only when the daemon's default logging driver is `json-file` or
`local` (read with `docker system info` inside the creation worker thread, per creation
attempt); under any other driver, such as journald or awslogs, or when the driver cannot
be read, no size options are set, since they make `docker run` fail. Resumed and running
guests are never recreated to pick it up, so they keep the options they were created
with, and sandbox containers stay unbounded because their tool output is read back from
their logs.

Limits also apply when a stopped guest resumes. For an `exited` or `created` guest the
engine resolves the target, passes
[aggregate admission](#optional-aggregate-memory-admission) for the target memory, and
then, before `docker start`, runs `docker update` with memory and swap together, CPUs
and PIDs, plus CPU shares: the tier's, or Docker's default 1024 without a tier (system
agents and agents without an organization), so a guest that left its tier drops the old
weight. It updates only when an inspected value differs from the target; without a tier,
any weight other than Docker's default (0, 1024 or absent) is a difference. An update failure is `runtime_failed` and
the guest stays stopped.

A running guest is reused unchanged and is never updated. A tier change, or a change to a tier's numbers, therefore reaches a guest at its next
stop and resume or at replacement. Docker's `unless-stopped` restarts do not pass through the engine, so
they neither reapply limits nor run admission. Compare the inspected and target limits
with `expected_limits` and `limits_drift` in the [metrics](#reconciliation-and-safe-observations).

### Gateway Resource Profile

OpenClaw 2026.12.1 sizes its Gateway from the smallest memory limit it can see: `gateway.resources.profile`
defaults to `auto`, which means `lean` below 8 GiB and `standard` above. Every guest limit above (2, 3 and 4 GiB) is
below that line, so guests already run the lean profile with a memory budget of 85% of their limit (1740.8, 2611.2 and
3481.6 MiB). In disposable 2 GiB guests lean started Knowledge storage on first use (the first `knowledge_*` call was
about 0.4 s slower than under `standard`), shared one worker host, and held about 140 to 200 MiB less total process
memory after the same four turns. From 2026.12.15 to 2026.12.17 a 2 GiB guest with the generated config and a scripted loopback model held 0.7 to 1.1 GiB at idle and 1.2 to 1.3 GiB after four scripted `exec` turns by `docker stats`, under the 1740.8 MiB budget (2026-12-22). The Photon image sets `MALLOC_ARENA_MAX=2`, as OpenClaw's own image does.

The engine writes no `gateway.resources` key by default. `OPENCLAW_GUEST_RESOURCE_PROFILE` (`auto`, `standard` or
`lean`, unset by default) writes `gateway.resources.profile`, but only for an agent whose state records OpenClaw
2026.12.1 or newer ([`state_version`](../app/services/openclaw_update_floor.py)). A gateway boot on a healthy database
and the startup migration from schema 40 to 41 left that version alone in the lab
([the schema floor](openclaw-updates.md#one-way-schema-floor)), so an agent created on 2026.11.x and migrated that way
still gets no key. OpenClaw 2026.11.x refuses the key (`gateway: Unrecognized key: "resources"`, exit 78, restart
loop) and a cutover rollback rewrites the generated config for the old image, so an older or unreadable state gets no
key. Set `lean` to pin today's behaviour or `standard` to opt a fleet out; leave it unset to accept `auto`. The engine
does not set `memoryBudgetMiB`.

A running guest does not pick the value up. Existing guests receive the key at their next config write, as with the
other generated keys, but the Gateway then logs `config change requires gateway restart`, waits for in-flight turns,
fails its restart preflight (`gateway restart preparation failed`) and keeps its current profile while staying up. The
value applies at the next guest start or replacement.

### Docker CLI And Image Pull Deadlines

The [settings](../app/config.py) define two deadlines:

| Setting | Default | Constraint |
|---|---:|---|
| `OPENCLAW_DOCKER_CLI_TIMEOUT_SECONDS` | `120` (2 minutes) | `0` to `3600` seconds; `0` leaves Docker CLI launches unbounded |
| `OPENCLAW_GUEST_IMAGE_PULL_TIMEOUT_SECONDS` | `1800` (30 minutes) | Above `0`, up to `86400` seconds |

`OPENCLAW_DOCKER_CLI_TIMEOUT_SECONDS` is the deadline for each Docker CLI launch made
by the [guest-management Docker client](../app/services/agent_manager.py)
(`agent_manager.docker_client`, built in `AgentManager._connect_docker`): inspect,
list, run, stop, remove, start and short exec. When it expires, the local CLI process
is killed and reaped, and the call fails as a Docker error (`DockerTimeout`, a
`DockerException`), so existing error handling applies. For example, container status
reads report `error`.

An expired launch has an **unknown** daemon-side outcome: the daemon may still
complete a run, stop or remove. The engine does not retry blindly. Recovery is the
next start's [owned-guest check](../app/services/guest_identity.py), which inspects
the recorded container, the canonical name (unless the recorded container already
carries it) and the legacy short name, and accepts only a container labelled with
this agent's `maraclaw.agent_id`.

Calls that carry their own deadline keep it: native gateway turns
([RPC](../app/services/openclaw_gateway_rpc.py),
[stream](../app/services/openclaw_gateway_stream.py)), which use a fixed 960 seconds,
and image pulls. The pull deadline is `OPENCLAW_GUEST_IMAGE_PULL_TIMEOUT_SECONDS`, for
a registry or digest-pinned guest image on ordinary starts and replacements and on
[OpenClaw upgrades](openclaw-updates.md#image-preparation-and-retry). The sandbox
[Docker backend](../app/services/sandbox/local/docker_backend.py) builds its own client
with the same CLI deadline, raised to `SANDBOX_MAX_TIMEOUT` when that is longer because
`container.wait` blocks for a whole execution (`0` leaves it unbounded), so a stalled
call cannot hold an anyio worker thread; it stays on anyio's threads, not the Docker lane.

Both values come from the settings object that `get_settings` caches, so a running
engine process keeps the value it first read; changing either needs a restart. The
CLI deadline is applied when the Docker client is constructed in
`AgentManager._connect_docker`: when `agent_manager` is imported, and again only if
Docker was unavailable then and `reacquire_docker_client` builds the client later (the
upgrade worker calls it). The pull deadline is read each time a pull starts, in the
[image check](../app/services/guest_image.py) and in the
[upgrade pull](../app/services/openclaw_update_docker.py).

## Optional Aggregate Memory Admission

When enabled, [admission](../app/services/guest_admission.py) sums actual Docker
memory hard limits of other `maraclaw.agent_id`-labelled guests in `running` or
`restarting` state on `DOCKER_NETWORK`. Guests with the same agent label are
excluded for replacement; stopped guests are not charged. It then adds the
prospective guest's **target** memory (its tier's, or the Pro tier's for a guest without one; see
[Guest Limits](#guest-limits)) for creation and for resuming an `exited` or `created`
guest. A resumed guest's own inspected limit is not charged: admission runs before the
limits update, so a refusal leaves the same container stopped, with its ID, image,
configuration and limits unchanged. Reusing an already-running guest does not perform a
new capacity admission. This is hard-limit accounting, not RSS or free-memory
measurement.

- A zero, missing or otherwise nonpositive peer memory limit fails closed with HTTP 409
  `guest_memory_unbounded`, as does a resumed guest whose inspection has no HostConfig
  or memory value. An over-budget start returns HTTP 409
  `guest_memory_capacity_exceeded`. Neither refusal removes the existing guest.
- `0` disables this guest inventory check and its global lock. A nonzero value
  smaller than the Ultra tier's 4 GiB is rejected by settings validation, so it covers
  at least one guest of any tier. Lowering the budget does not evict or resize existing guests.
- Inventory is read in one batch: one `docker container list` plus one batch
  `docker container inspect` per 100 containers, not one or more inspects per guest.
  A guest that disappears between the listing and the inspect is left out and is not
  charged against capacity. A malformed or mismatched batch answer is a failed
  inventory, and admission refuses the start with `runtime_failed`.
- Lock order is the per-agent flock first, then the shared agents-root
  `_setup_locks/_guest_admission.lock`. The global lock spans inventory,
  replacement and Docker creation, or the existing-container start on resume.
  A start waits for it in bounded one-second attempts and checks its start operation
  between them, so Stop can end a queued start.
  All cooperating engine processes must share that filesystem/agents root,
  Docker daemon, deployment network and consistent
  settings. Lock or Docker inventory failure is a preparation failure, not
  permission to bypass admission.

This coordinates **engine-managed starts on a single host**. Docker automatic
restarts, manual Docker operations and multi-host starts are outside its
coordination; it is not a distributed reservation system. It does not account for
all non-guest workloads or reserve host/CPU headroom. The operator must choose the
aggregate budget against actual host capacity and other workloads. It is not
derived from, or shared atomically with, deployment admission. Deployment host
reserves and unlimited-external-allocation refusal remain unchanged.

## Workspace Disk Quota

Every organization gets a measured soft quota per agent: the workspace disk
allowance in the [tier table](#guest-limits). Usage is the agent's host directory
(`<STORAGE_LOCAL_ROOT or AGENT_DATA_DIR>/<agent id>`, mounted at
`/home/node/custom-state`) plus the guest container's writable layer. Neither Docker
nor the filesystem enforces it: a guest can write past it and the engine notices at the
next measurement. System agents and agents without an organization have no quota. The managed S3 quota is separate and unchanged
([managed-storage-quota.md](managed-storage-quota.md)).

The required worker loop `agent_workspace_quota`
([loop](../app/services/agent_workspace_quota_worker.py),
[measurement](../app/services/agent_workspace_quota.py)) reads non-system agents that
belong to an organization in id-ordered pages of 50, measures up to
`AGENT_WORKSPACE_QUOTA_CONCURRENCY` of a page at once (default `4`, range `1` to `32`; each
in-flight agent holds one directory-walk thread of the [guest I/O lane](../app/services/guest_io.py) and may run one Docker layer read), then
sleeps `AGENT_WORKSPACE_QUOTA_INTERVAL_SECONDS` (default `600`, range `30` to `86400`). A pass
takes about the fleet size divided by the concurrency in directory walks. One agent's
failure is logged and the pass continues. The pass reads every page against the instant it
began. Agents that a request handed over for a re-measure after their latest failed walk
started, or whose failed walk's retry time (below) has come, are paged before all others.
The rest follow in id order, except agents still waiting out a failed walk and agents
already measured since the pass began, so no agent is measured twice in a pass and the
worker keeps no list of ids between pages.

- The directory size sums regular files. Symlinks are neither followed nor counted, a
  hard-linked file counts once, and unreadable or vanished entries are skipped.
- The layer size is `docker container inspect --size` (`SizeRw`) for the recorded
  container, run through the local CLI with a 60-second bound. When Docker cannot
  answer, the previously stored layer size is kept (0 if none), so a failed read does
  not flip the block. An agent without a container counts 0 for the layer. Once one
  read in a pass times out or the CLI cannot start, the rest of that pass skips layer
  reads and keeps the stored sizes (one warning per pass), so a stalled daemon costs a
  pass one 60-second wait, not one per agent. A failed exit for a single container (for
  example one that no longer exists) skips only that agent's read.
- Exec scratch counts. OpenClaw 2026.12.1 points `TMPDIR`, `TMP` and `TEMP` of agent commands at
  `workspace/.openclaw/tmp` inside the agent directory, so temp files and caches from commands are measured here, are
  not mirrored (the dot segment keeps them out of the mirror scope) and are not in state snapshots, and OpenClaw deletes
  them 24 hours after their newest change (hourly maintenance, no setting). A burst of large temp files can hold an
  agent over quota for up to about a day. Anything that must survive, such as outbound media, has to be written outside
  `.openclaw/tmp`.
- Each result is stored in `agent_workspace_usage` with the tier's limit. The agent is
  over quota while usage is greater than the limit. A tier change applies at the next
  measurement. An agent that no longer has an allowance (a system agent, or one without
  an organization) loses its row.
- Measurements are ordered by when they started, not when they land. A measurement
  whose start is older than the stored one is dropped (no write, no alert), so a slow
  pass cannot undo the re-measure that follows a file delete. The same holds for the
  worker's concurrent lanes: the later start is what stays stored, the alert is claimed
  once per overage, and each stored measurement feeds the resource-pressure episodes once.
- A guest I/O lane with no room turns the walk away before it starts (a shutdown closes the lane the same way): nothing is
  stored, sampled or alerted and the stored row stands, the worker logs that agent and measures it in its next pass, and
  a request's re-measure hands the agent to the worker as for a slower one.
- A directory walk that passes its 120-second deadline stops and is recorded on the
  agent's row (`walk_failed_at`), so it is visible, with the number of walks in a row that
  failed (`walk_failures`) and the earliest instant the worker may walk the agent again
  (`walk_retry_at`). The wait counts from the start of the failed walk: 10 minutes after
  the first failure, twice as long after each further one (20, 40, 80 and 160 minutes), and
  6 hours at most. It is stored with the row, so a restart never shortens it, and it holds
  for an agent that was never measured too. Ten minutes is about one pass at the default
  interval, and a tree that never finishes costs at most four walks a day once it reaches
  the cap. Until the wait is over the worker leaves the agent alone; a re-measure a
  request handed over (below) skips it once: the next pass walks the agent, and if that
  walk fails too the schedule goes on with its next wait. The platform-admin runtime
  inventory (`GET /api/admin/companies/{id}/runtime`) returns `walk_failed_at` per agent
  with `remeasure_requested_at` and `measured_at`. A failed walk is not a measurement: the
  stored sizes, `over_since` and alert state stay as they were, so it neither lifts nor
  creates a block, and nothing is sampled or alerted.
  An agent that was never measured gets a row with an empty `measured_at` and zero
  placeholder sizes, which blocks nothing; any later measurement replaces it. Failures and
  measurements are ordered by when they started: a stored measurement that started at or
  after the failure clears it with its count and wait, one that started before a later
  failure leaves it, and a failed walk that started before a stored measurement is dropped.

While an agent is over quota, only **new human work** is refused. The check runs in the
accepting transaction, right before the per-agent daily message charge:

| Entry | Outcome |
|---|---|
| Web chat | `turn_rejected` with reason `quota_exceeded` |
| IM channel events | Refused like other quota refusals (see [daily messages](organization-pricing.md#per-agent-daily-messages)) |
| Personal WhatsApp originals | The existing `quota_rejected` outcome; nothing is charged |
| Any REST route the error escapes from | 507 with `detail` `{code: "workspace_disk_quota_exceeded", message, used_bytes, limit_bytes, dir_bytes, layer_bytes}` (`used_bytes` is `dir_bytes + layer_bytes`) |

Triggers, work that was already accepted, report delivery, starting the guest and
deleting files are not blocked. `GET /api/agents/{id}/lifecycle` lists
`workspace_disk_exceeded` in `blocking_codes` while the block holds (see
[Recorded Lifecycle State](#recorded-lifecycle-state)).

The first measurement that finds an agent over quota sends one `system_alert`
notification to the agent's creator, naming the split ("files X, container Y").
`notified_at` is claimed with a conditional update, so one process sends it, and it
clears when a measurement finds the agent back under quota, so the next overage alerts
again.

`DELETE /api/agents/{id}/files/content` re-measures an agent that is currently blocked and
waits at most 5 seconds for it, so deleting enough files lifts the block at once when the
workspace can be walked in that time. A slower re-measure, or one the guest I/O lane has no room for, is stopped and the agent's row is
marked for priority re-measurement (`remeasure_requested_at`): the worker measures it first
in its next pass, and the block lifts as soon as that measurement finds the workspace under
its allowance. While an earlier hand-off is younger than the walk deadline, a further delete
only renews the mark instead of starting another walk. The re-measure never fails the delete.
The start that recreates a guest to clear a layer-caused block waits the same way.

When the host files alone fit the allowance, the container's writable layer is the
cause: the refusal message and the alert then say to stop and start the agent, and
[Start](../app/services/guest_start.py) recreates the stopped owned guest through the
replacement path (same ownership, flock, admission, readiness and start-intent rules,
the tier's limits, the guest's own image) instead of resuming it, so caches, temporary
files and in-container installs are dropped while the host directory carries over
(see [what carries over](#lost-guest-recovery)), and the agent is re-measured at once to
lift the block. When the files alone exceed the allowance the message says to delete
files and Start resumes as before; a running guest, or a guest without the host state
mount, is never recreated.

## Workspace Mirror

In S3 storage mode the worker loop `workspace_mirror`
([loop](../app/services/workspace_mirror_worker.py),
[pass](../app/services/workspace_mirror.py)) copies guest files between the host agent
directory and the agent's durable storage in both directions: `workspace/`, `memory/`,
`daily_reports/`, `skills/`, `media/outbound/` and the root `AGENTS.md`,
`HEARTBEAT.md`, `soul.md` and `state.json`. It runs every
`WORKSPACE_MIRROR_INTERVAL_SECONDS` (default `60`) for OpenClaw agents (system agents included) in
`running`, `idle`, `stopped` and `error`, and skips an agent whose setup lock stays
exclusively held for more than a second, whose OpenClaw upgrade is active or whose
company-transfer cleanup is pending. Local storage is the agent directory itself, so the
loop is idle there.

A start that rehydrates pulls first: `_apply_guest_state` calls
[`pull_durable_state`](../app/services/agent_materialize.py) under the exclusive flock
the start already holds. That pass only pulls: it writes nothing to storage and charges
no quota. If the directory has no finished mirror generation and the pass fails or runs
out of its 120-second budget, the start fails with `WorkspaceRestoreError`, because
storage could not restore a workspace with no usable local copy. With a finished
generation the failure is logged and the start goes on.
A skill folder whose replacement stopped part way is settled first; one that cannot be settled while storage is the
guest's own tree fails the start with `WorkspaceRestoreError` too
([Skill folder replacement](workspace-mirror.md#skill-folder-replacement)).
Upgrades start with `rehydrate=False` and skip the pull. They settle nothing either, so they refuse the start, with
`WorkspaceRestoreError` before any state is written, while a skill folder of the guest's own tree is half replaced.

Mirrored files count against the managed S3 quota
([managed-storage-quota.md](managed-storage-quota.md)), not against the workspace disk
allowance above, which measures the host directory and the writable layer. Scope,
conflict rule, freezes, quota behaviour and limits: [workspace-mirror.md](workspace-mirror.md).

The rest of the OpenClaw state in the agent directory (sessions, Knowledge, auth
profiles, the gateway token) is covered by state snapshots: the worker loop
`agent_state_snapshot` keeps one current archive per agent in S3, and a rehydrating
start on a directory without OpenClaw state restores it before the mirror pull
([agent-state-snapshots.md](agent-state-snapshots.md)).

## Resource Pressure Episodes

Platform admins need evidence of which organizations outgrow their tier. The engine
records it in `agent_resource_pressure_episodes`: one row per continuous stretch (an
episode) in which a resource of a non-system agent of an organization stayed at or above
`AGENT_RESOURCE_PRESSURE_THRESHOLD` (default `0.9`, above 0 and at most 1) of its
limit, per agent and resource, plus one row for each OOM kill of a guest. Units are
bytes, except `cpu` in millicpus.

| Resource | Sample | Limit |
|---|---|---|
| `memory` | Guest memory usage from `docker stats` | The guest's inspected memory limit |
| `cpu` | `docker stats` CPU percent, as millicpus | The guest's inspected CPU limit |
| `workspace_disk` | Host directory plus writable layer, fed by the [quota pass](#workspace-disk-quota) | The tier's workspace disk allowance |
| `managed_storage` | Managed S3 bytes charged to the agent (`agent_storage_usage`) | The tier's storage limit |

The required worker loop `agent_resource_pressure`
([loop](../app/services/agent_resource_pressure_worker.py),
[episodes](../app/services/agent_resource_pressure.py)) first closes the episodes of
agents that no longer exist, then reads agents in id-ordered pages of 50 and sleeps
`AGENT_RESOURCE_PRESSURE_INTERVAL_SECONDS` (default `300`, range `30` to `86400`).
Per page it runs one batched `docker container inspect` and one `docker stats` through
the local CLI (60-second bound each); a failed Docker read skips guest sampling for
that page with a warning, and a failing agent or step never stops the rest. Disk
samples arrive at the quota pass's interval instead.

- The first sample at or above the threshold opens an episode. Later samples extend it
  (`last_seen_at`, `sample_count`, and the peak and its detail when the ratio is higher).
  `tier` and `threshold_ratio` keep their values from when it opened.
- The first sample below the threshold closes it. An episode also closes when its
  agent's guest stops or disappears (memory and CPU), when the agent becomes a system
  agent or loses its organization, is deleted or moves to another organization.
  `detail.closed_reason` records why: `below_threshold`, `guest_not_running`,
  `agent_gone` or `tenant_changed`.
- An OOM-killed guest adds one `kind=oom_kill` row per kill (resource `memory`, peak at
  the limit, ratio 1, already ended). The worker keeps one long-lived
  `docker events --filter event=oom` reader for labelled guests
  ([reader](../app/services/agent_resource_pressure_events.py)), so a kill of the guest's
  main process is recorded when it happens, although the `unless-stopped` restart clears
  `OOMKilled` within seconds; a kill of a child process of a running guest is recorded
  the same way. The key is the container ID plus Docker's event time in nanoseconds, so
  a repeated line or several workers do not duplicate a row. When `docker events` exits
  or cannot start the reader restarts it with a capped backoff (1 to 60 seconds); it
  never delays a pass and never makes the worker unready. Each pass still reads
  `OOMKilled` as a fallback for kills the reader missed, and skips a flag whose kill
  the reader already stored since the guest's latest start.

The data is sampled, so read it as a lower bound. Durations run from the first to the
last sample at or above the threshold. A spike between two passes is missed. OOM kills
are not sampled: only one that happens while the reader is down (Docker unreachable, or
the restart backoff) and is no longer visible as an `OOMKilled` flag at the next pass
can be missed.

Rows have no foreign key to agents, so they survive agent deletion (`agent_id` stays,
`agent_name` is the name when recorded), and they are deleted with their company.
Platform admins read them through the
[`/api/admin/resource-pressure`](admin-apis.md) endpoints: the summary (unpaged, or in
pages of organizations with the company and upgrade totals of the whole result), episode
pages, and the CSV (with a Bearer token, or a single-use ticket for a plain browser
download). In the summary, `suggested_tier` is a heuristic, not a quote:

- It uses the organization's tier (`current_tier`, `tenants.tier`) and only episodes
  recorded under that tier, so a tier change starts from a clean slate.
- For each resource it takes the highest peak seen and picks the smallest higher tier
  whose limit keeps that peak below the threshold ratio. An OOM kill counts as a peak at
  the guest's memory limit when it was killed. The suggestion is the highest of the
  per-resource picks.
- A peak that already fits under the threshold of the current tier's own limit suggests
  nothing. That is the case of a guest still running with an older, lower tier's
  limits after an upgrade: its next resume applies the current limits.
- It is null at the top tier and when no higher tier fits.

## Ports And Durable Failures

New and replacement guests publish their gateway port on host `127.0.0.1`
only. Inside the Docker network, the gateway retains `bind: lan` and token
authentication; native turns connect to loopback from inside the owned guest. The Control UI is
off (`gateway.controlUi.enabled: false`): nothing in the platform uses the dashboard, readiness is
the in-guest `/readyz` and native turns use the Gateway WebSocket. The key hot-applies, so a running
guest stops serving the dashboard pages (`/` answers 404) without a restart, and the 2026.11.13
rollback image accepts it. The generated
`openclaw.json` still declares `gateway.controlUi.allowedOrigins` as exactly
`http://localhost:18789` and `http://127.0.0.1:18789` (no wildcard): without them OpenClaw
seeds the same two origins in memory at every startup for the non-loopback bind, with the UI on or
off, and logs the seeding. The engine rewrites
`gateway` wholesale on each config write, so extra origins added by hand to a guest's
`openclaw.json`, or a re-enabled UI, are not retained. OpenClaw's generic non-loopback warning still
appears because it checks the in-container bind address, not authentication,
origins or Docker's host binding; it is expected. Existing guests retain
their original published binding until explicitly recreated. Their config gains
`enabled: false` when the engine next rewrites it, such as on the next gated work
turn or replacement/upgrade; the key hot-reloads without a gateway restart.
The seeding notice is absent on the next gateway startup with that config.
This change does not proactively migrate or restart existing guests.

Config writes retain guest-owned fields, including agent identity and model policy,
alongside MCP/skill/plugin entries, the plugin slots and custom skill roots. The guest image
selects the memory plugin (Knowledge) in `plugins.slots`, so the engine writes no `plugins.slots`, Knowledge
entry or `memory` keys. Platform model selections, aliases, provider credentials, gateway and tool settings remain
authoritative; retired managed values, such as the former embedding-backed `memory.search`, are removed
rather than merged back in.

The generated `openclaw.json` also carries `models.providers` for the primary and fallback
pool rows and for the company catalog ([`resolve_guest_endpoints`](../app/services/guest_providers.py)),
so a pool row's `base_url` reaches the guest. The company catalog is every enabled API-key
row of the agent's company that holds a stored key
([`company_provider_catalog`](../app/services/enterprise_llm.py), read from the database at
each config write and sorted by id; a row whose stored key cannot be read is skipped with a
warning). Its keys go into `env.vars` as well, so every guest holds every enabled company
model's key. The catalog only adds: the assigned rows (primary and fallback) get exactly what
they get without a catalog, a variable that an assigned row maps to (whatever that row's key
state) never takes a catalog key, and the entry of an assigned row's provider is resolved from
the assigned rows alone and then also lists the models of the catalog rows on the same
provider id and effective endpoint (a catalog row of that variable on another endpoint is
ignored: no key, no entry, no warning). A variable that no assigned row uses comes from the
catalog rows alone: the first keyed row in id order supplies the key and owns the entry, and
the others are ignored without a warning, because a conflict warning only ever names assigned
rows. A provider the guest signs in to (a selected subscription row) or stores an OAuth
profile for (`openai:default`, `xai:default`) is left out of the catalog entirely: no key and no
entry of it. The allowlist (`modelPolicy.allow`), the alias map
(`agents.defaults.models`) and the `auth` block stay assigned-only. The reasoning effort of
every assigned row, API-key or subscription alike, is written to its alias entry as
OpenClaw's default thinking level, beside the entry's `cacheRetention`: `params.thinking`
from `guest_thinking_level`, where `none` is `off` and an unset effort writes no key. The
guest clamps an unsupported inherited level per run instead of failing, so an effort edit
reaches every guest through the company push. When the primary and the fallback resolve to
one model ref, the primary row owns that ref's alias label and its thinking level. With a
non-empty catalog
`env.vars` is sorted by variable name (`MARACLAW_API_BASE` last), `models.providers` by
provider id and each entry's `models[]` by model id, so the same rows give the same text
whichever slots hold them; an empty catalog keeps the slot-ordered output. A subscription
row (SuperGrok, ChatGPT) is never in the catalog and has no pool endpoint, so it
contributes no entry of its own, but it can withhold the entry of the id it signs in to
(below). The URL is trimmed, a trailing `/` is stripped and the provider is
resolved through the registry aliases before the URL is compared with the registry's
default URL for that provider. Per provider
([`_POLICIES`](../app/services/guest_providers.py); `compat` comes from
`llm/reasoning.guest_model_compat` and is written on a model whose row sets any effort,
`none` included; `reasoning: true` follows `llm/reasoning.guest_off_needs_reasoning`, below):

| Provider | Guest id | Entry | `models[]` | `compat` |
|---|---|---|---|---|
| openai, openrouter, anthropic | same | `baseUrl` only when the URL differs from the default | rows that declare something (below) | none |
| gemini | `google` | never a `baseUrl` | rows that declare something | none |
| grok, xai | `xai` | `baseUrl` only when the URL differs from the default | never | none |
| deepseek | same | full: URL (the registry default when empty), `api`, `apiKey` | every row | `supportedReasoningEfforts` low to max |
| qwen | same | full | every row | `thinkingFormat: "qwen"` |
| openai-response | same | full, `openai-responses` | every row | `supportsReasoningEffort`, `supportedReasoningEfforts` none to max, `reasoningEffortMap` off to none |
| kimi, zhipu, baidu | same | full | every row | none |
| custom | same | full, plus `auth: "none"` when no key is referenced | every row | none |
| vllm, sglang | same | full at any URL, the default included | every row | none |
| ollama | same | full, `api: "ollama"`, the URL without a trailing `/v1` | every row | none |
| azure | same | full, `openai-responses`, only when the URL ends in `/openai/v1` | every row | none |
| minimax | same | none | never | none |

An anthropic URL ending in `/v1/messages` loses that suffix before it is compared with the
default and before it is written, as the engine's own client strips it too, so the full
endpoint of the default host is no move at all; a trailing `/v1` stays, which the guest's
anthropic transport accepts.

A model holds only what its row sets: `input: ["text", "image"]` when the row supports
vision, `maxTokens` when `max_output_tokens` is positive and `reasoning: true` when the
effort is set and not `none`, or when any effort, `none` included, is set on a provider whose
off signal needs it (deepseek, qwen, openai-response, and openrouter once the model is declared
for something else): a declared model replaces the plugin's own reasoning flag, and OpenClaw
sends an off signal only for a model that declares reasoning. On openai, anthropic and gemini
a `none` declares nothing, because a reasoning declaration there makes OpenClaw send an effort
of `none`, which the API rejects. A full entry lists every row as `{id, name, ...}`; a bundled
entry (openai, openrouter, anthropic, gemini) lists only the rows that declare one of those
three, so an effort of `none` alone leaves it without an entry. Rows of one model name merge:
vision on any row, the largest positive max output, an effort on any row.

Every other model of an `openai-completions` entry gets `reasoning: false`. Since 2026.12.17 OpenClaw stores the
thinking a model streams when its entry leaves `reasoning` out, and sends it back in every later request
(`reasoning_content`, `reasoning` or `reasoning_text`), or as plain text to the next model after a switch. It retries
without the field only for a 400 that calls it unsupported in wording it recognises. In a lab with a scripted
endpoint, two other 400 wordings and a 422 failed the turn and the next one in the same session, while with
`reasoning: false` 2026.12.17 sent the same requests as 2026.12.16 (2026-12-22). A row with an effort above `none`
keeps and returns its thinking, as before, and so do the ids OpenClaw knows to require it, such as `kimi-k2.6`.

- Bundled ids (openai, openrouter, anthropic, xai, gemini) keep their plugin's protocol,
  catalog and key handling. A row at the default URL, which is what the admin form prefills,
  and without a declaration leaves the config byte-identical to before, except that a gemini
  row's refs are `google/<model>`: the guest has no plugin called `gemini`, so `gemini/<model>`
  was an unknown model. The key variable stays `GEMINI_API_KEY`, which the google plugin reads.
  A declaration on an id the plugin already knows merges field by field over its catalog
  entry (lab, openai). xai never gets `models`: an explicit xai model replaces the plugin's own
  and turns its reasoning off unless it says `reasoning: true`. The id keeps its image's API
  path (lab, mock provider, model `gpt-6.2-sol`: `/v1/responses` on 2026.12.1,
  `/v1/chat/completions` on 2026.11.13).
- While a selected ChatGPT (openai) or Grok (xai) subscription row signs in to the id, and
  while the guest's state still stores that id's OAuth profile (`openai:default`,
  `xai:default` in `authProfiles.store`, which survives deselecting the row), the generated
  config withholds that id's whole entry, its `baseUrl` and its declared `models` alike: a
  keyed row of that id on another URL gets no entry and its key goes to the default endpoint,
  as before the row's `base_url` was sent. A warning names the provider id. The engine only
  reads that profile and never writes it, except that the credential cleanup of a company
  transfer deletes the source company's login: the `authProfiles.store` row of
  `state/openclaw.sqlite`, `auth-profiles.json` and `credentials/oauth.json` with their
  `.migrated-*` archives, the pre-migration copy of the state database and the agent
  database's `auth_profile_store` rows. After a transfer the entry is withheld again only while
  the destination company's own selected subscription row signs in to that id (or after its
  login import). The reason: OpenClaw sends an OAuth token to the overridden endpoint of its
  own provider (OAuth tokens and `baseUrl`, below). The row's effort still reaches the guest
  as `params.thinking`.
- vllm and sglang always get a full entry, even at the default URL: a `baseUrl`-only entry
  makes OpenClaw skip model discovery and loses the row's vision, effort and max tokens.
  ollama gets the URL without a trailing `/v1` and `api: "ollama"`, because the guest talks
  Ollama's native `/api/chat` (a `/v1` URL selects the legacy mode). OpenClaw registers all
  three only while their key variable is set, so a keyless row gets a placeholder as that
  variable's value (`vllm-local`, `sglang-local`, `ollama-local`).
- azure gets its entry only when the row's URL ends in `/openai/v1` and the model name is the
  deployment name; any other URL shape would post to the wrong route, so the row gets none.
- Every other provider (deepseek, qwen, zhipu, baidu, kimi, custom, openai-response) gets a
  full entry: the row's URL (the registry default when the row has none), an explicit `api`
  (`openai-completions`, `openai-responses` for openai-response), `models[]` from the rows
  of that provider and `apiKey: "${ENV}"`.
- minimax gets nothing: the bundled plugin ignores the row's URL and vision flag (a known
  gap).

The `apiKey` reference is written only when the row has a key, the variable is in
`env.vars` and its name matches `[A-Z][A-Z0-9_]*`. A keyless row gets an entry without
`apiKey` (lab: it loads and runs a turn), and so does a provider string such as `z.ai`. A
keyless custom entry gets `auth: "none"` instead, which a keyless non-loopback host needs. A
keyless vllm, sglang or ollama row supplies its variable with the placeholder, so the entry
references it; a keyed row of the variable always beats the placeholder.
The variable is `guest_provider_env_key`: the provider id in upper case plus `_API_KEY` with
`-` replaced by `_`, and `XAI_API_KEY` for `grok`, `xai`, `x-ai` and `x_ai`. Among the
registry providers only `grok` and `openai-response` (`OPENAI_RESPONSE_API_KEY`) differ
from the plain upper-case name, so a keyed openai-response row authenticates (lab, mock
provider, 2026.12.1 and 2026.11.13: the request to the row's `base_url` carried the row's
key as bearer). There is one entry per guest key variable, owned by the row whose
key the guest receives under it, so a key never travels to another row's URL. That row
is the first usable row of the variable: an xAI key that is not a console key is
skipped, so the next xAI row supplies the variable and owns the endpoint. A variable
no row supplies is owned by its first keyed row (else its first row), and that entry
carries no `apiKey`. Rows of the same variable on another endpoint, or under another
spelling of the provider id (`openai-response` and `openai_response` share
`OPENAI_RESPONSE_API_KEY`), are left out and a warning names the provider id (never a
key).
`_guest_config_fingerprint` includes the effective endpoints with their key variable names,
so two `write_guest_config` calls that differ only in `base_url` both write. It also covers
the key digest of every catalog row the config uses (in id order, so the order the rows were
listed in does not matter; a row of a provider the guest signs in to or stores a profile for
is out of the digest as it is out of the file) and the endpoints resolved with those rows, so
adding, removing or rewriting such a row rewrites the file. The token of each assigned row
also carries the thinking level its alias entry gets (the primary's when both slots share a
ref), so an effort edit rewrites the file; the declared models and `compat` blocks are in
the endpoints, and a catalog-only row has no alias entry and no token. Its prefix is
`native-gateway-rpc-v4`.

What the guest does with `params.thinking` (OpenClaw 2026.12.3 guest). The engine writes the
row's level unclamped and the guest clamps a level the model's profile lacks, per run and
without an error: to the highest listed level below it, else to the lowest level above `off`.

- openrouter: `off` sends `reasoning.enabled: false` on a model that is not declared or
  declares `reasoning: true`. On the on/off nemotron VL model the default and `high` sent
  `reasoning.enabled: true`; levels low to max were not captured live. A declared model
  without `reasoning` is a non-reasoning model for OpenClaw and sends nothing for `off`, which
  is why the engine declares `reasoning: true` on a declared openrouter model whose row sets an
  effort.
- openai (gpt-6 ids): minimal (as low), low, medium, high, xhigh and max, `ultra` as `max`;
  `off` is clamped to low, so a bundled openai id cannot be switched off; unset is medium.
- anthropic: opus-5-5 and fable-5 offer low to max with no `off` (`off` and minimal become
  low; thinking is always adaptive); sonnet-5-5 and haiku-5-5 offer `off` to max (`off`
  thinks between tools). A non-claude id with a declared `reasoning: true` collapses to an
  on/off budget (`off` disables it). A claude id keeps image input whatever the row says,
  and a non-claude id needs an entry or it takes the wrong protocol.
- gemini (google plugin): off, minimal (as low), low, medium, adaptive and high; Gemini 3
  cannot be switched off (`off` becomes thinking level low); xhigh and max become high. Since
  2026.12.17 only Gemini 2.5 leaves the level to Google on `adaptive`; other Gemini models run
  at a fixed level (the model's default, else medium).
- xai: frontier ids from 4.6 offer low to xhigh with no `off` (`none` becomes low, max
  becomes xhigh); grok-4.5 offers low to high; grok-4.3 offers `off` and minimal to high;
  grok-3-mini, 4.20 and build take no effort.
- deepseek (ids deepseek-flash, deepseek-v4-flash, deepseek-v4-pro): `off` disables
  thinking, minimal to high send `reasoning_effort: high` with thinking enabled, xhigh and
  max send `max` (offered only through the compat list). Three wire states: off, high, max.
- qwen: without compat only `reasoning_effort` goes out; with `thinkingFormat: "qwen"` the
  level is a binary `enable_thinking`, and `none` goes out as `enable_thinking: false` on a
  model that declares `reasoning: true` (a `none` without it sends nothing).
- openai-response and azure (`openai-responses`): `reasoning: true` alone offers low to high,
  `off` omits the field and xhigh and max become high; with the openai-response compat on a
  model that declares `reasoning: true`, `off` goes out as `reasoning: {"effort": "none"}` and
  xhigh passes (the compat without `reasoning: true` omits the field).
- vllm, sglang and custom: `reasoning: true` sends `reasoning_effort`, `off` is omitted and
  xhigh and max become high. ollama sends the native `think`: `off` is false, low, medium and
  high as such, xhigh and max become high.
- kimi: K3 always reasons and documents only low, high and max (medium as high would need a
  `thinkingLevelMap`, which the engine never writes). zhipu: on the real zai host an effort
  is a no-op except `off`, which disables thinking. baidu: not known whether an effort
  reaches Qianfan. minimax: M3 offers `off` and adaptive only, and gets no entry.

OAuth tokens and `baseUrl` (lab, mock provider with sentinel tokens on an `--internal`
network with a sinkhole for the real hostnames, run on 2026.12.1 and 2026.11.13 with
identical results; the engine's own renderer and `_sync_guest_oauth`, plus the one-off
`openclaw doctor --fix` the engine runs before the gateway when it has written OAuth
profiles). Without an override a subscription token goes to its default host (openai:
chatgpt.com, api `openai-chatgpt-responses`; xai: api.x.ai). Per provider id:

- xai: OAuth follows `models.providers.xai.baseUrl`. With a hand-added override and no keyed
  row the Grok token reached the mock. With the engine's own config for a keyed xai row on a
  proxy beside a Grok row, in either order, the request to the proxy carried the subscription
  token instead of the key (`auth.order.xai` pins the profile). After the Grok row was
  deselected, the profile stored in the guest still went to the keyed row's URL.
- openai: the engine's entry (`baseUrl` only) selects OpenClaw's api-key route, so OpenClaw
  refuses to use the ChatGPT profile on it before any request (`Explicit auth order for
  openai has no usable profiles`; no token left the guest, no request reached the mock or the
  sinkhole). With `api: openai-chatgpt-responses` added to the entry by hand the ChatGPT
  token reached the mock, and so did the stored profile after the row was deselected. The
  openai guard is therefore a precaution on the engine's current shape and a measured
  protection once the entry names the OAuth route.
- Guard: the generated config withholds the bundled `baseUrl` entry of openai or xai while a
  selected row signs in to it (ChatGPT to openai, Grok to xai; one mapping feeds the
  config's `auth` block and this rule) and while the guest still stores that id's OAuth
  profile (read from `state/openclaw.sqlite` on the guest-config lane and part of the
  fingerprint; the paid-transfer cleanup runs the same write on its own thread). The
  keyed same-id row's key then goes to the default endpoint, as before the row's `base_url`
  was sent. With the guard, the same cells on both images (subscription first, keyed first
  with the mock accepting and with it answering 429, stale profile after deselection, a
  ChatGPT row beside a keyed xai proxy) showed zero OAuth tokens at the mock; the keyed-only
  control still sent its key to the proxy. Also fixed: a ChatGPT row no longer writes its
  token into `xai:default` (its JWT passed the OAuth-shape check), which had sent the OpenAI
  token to a keyed xai row's proxy.

Also observed: a mixed ChatGPT plus keyed openai config never authenticates the keyed row
with its key (`auth.order.openai` pins the profile), with or without a proxy, so the guard
changes nothing observable for that pairing. Guests that stored an `xai:default` profile
holding an OpenAI token before this fix keep it. Not verified: the keyed-first xai cell
with a mock answering 429 to the key never got a 429, because the request carried the Grok
token instead of the key.

Hot and restart-required changes (lab, 2026.12.1, mock provider): a `base_url` edit written
through `write_guest_config` reaches the new endpoint on the next turn without restarting
the guest (`models.providers.<id>.baseUrl` is a hot-reload path; same Gateway `bootId`,
container not restarted). A key change is not hot: after `env.vars.<NAME>` changed, the
Gateway logged `config change requires gateway restart (env.vars.<NAME>)` and the next turn
still used the old key, so a rotated key needs a guest restart. The same holds for the
`openai-response` variable rename: a guest started before it keeps the old variable and
sends OpenClaw's placeholder bearer until its next start, although the engine rewrites the
config at its next write. The resolved key is not persisted under `agents/main/agent` (only
`openclaw-agent.sqlite` files, no `models.json`, on 2026.12.1 and 2026.11.13); on disk it
exists only under `env.vars` in `openclaw.json` and in the copies OpenClaw keeps beside it
(`openclaw.json.last-good`, `openclaw.json.bak`, `.bak.1`, `.bak.2`; the transfer scrub removes
every `openclaw.json.*` sibling).

With the company catalog, a switch of the company primary or fallback between providers
the guest's config already holds changes only `agents.defaults.model`,
`agents.defaults.modelPolicy.allow` and `agents.defaults.models`, which are hot-reload
paths, so it needs no restart; `models.providers.<id>.baseUrl` and
`models.providers.<id>.models` are hot-reload paths too (lab, 2026.12.3: every observed
`models.providers` change was applied with `config hot reload applied`). Only a change to
`env.vars`, a key added, rotated or removed, is restart-class: the Gateway logs
`config change requires gateway restart (env.vars.<NAME>)`. That covers a provider or
key added after the guest started (a new enabled company model of a new provider, or a
new key), a rotated key, and a switch between two same-provider rows with different keys
(one variable holds only the assigned row's key). Where the in-place restart preflight
fails (the lab, Docker Desktop for Mac: `gateway restart preparation failed`) the Gateway
drops the whole write, the model changes in it included, and keeps its previous
configuration; a write that removed a key and changed the primary was dropped the same
way. The next write that touches only hot-reload paths is applied and carries the pending
key and provider entry with it (lab: a model switch after a new key was added reached the
new provider with that key, no restart). A turn is refused (`Model override "<ref>" is not
allowed ... agents.defaults.modelPolicy.allow`) only when one write carries both an
`env.vars` change and the allowlist or primary change, for example a claim-time write
after a push that was deferred while the guest was busy. The engine retries such a turn
("A turn refused by the model allowlist" in
[shared-openclaw-runtime.md](shared-openclaw-runtime.md)); a later hot write or a guest
restart clears the refusal. Every guest holds every enabled company model's key in
`openclaw.json` and the copies OpenClaw keeps beside it; the company transfer's credential
scrub removes them, and replaces
[copies of them elsewhere](company-admissions.md#copies-of-the-companys-keys). Subscription
rows are not catalog rows (their logins live in the guest's OpenClaw auth store, not in
`env.vars`), but the scrub removes those logins too.

Proven live on 2026.12.1 against the mock provider: custom (keyed and keyless), deepseek,
openai-response (keyed), and openai, xai, vllm and sglang (`baseUrl` only; openai and xai also
on 2026.11.13: the keyed-only control sent the row's key to the mock). Not proven live:
openrouter with `baseUrl` only, and qwen, zhipu, baidu and kimi (the same entry shape as
deepseek). A keyless vllm row (no `VLLM_API_KEY`) does not run in the bundled vllm provider
(turn error, no request); the entry is not the cause.

Proven and not proven for the effort and declaration policy above. Live, with a real free
OpenRouter vision model on a 2026.12.3 guest: `params.thinking` reached the wire (`off` as
`reasoning.enabled: false`, the default and `high` as `true`), and an `openrouter` entry with
`models: [{id, name, input: ["text", "image"], reasoning: true, maxTokens}]` beside its
`baseUrl` applied the max tokens and the image input. On the real OpenRouter catalog route
(nvidia/nemotron-3.5-super-vl:free, thinking `off`) a declared model without `reasoning` spent
190 of 204 output tokens on reasoning, with `reasoning: true` 0 and with no entry 0; with the
engine's declaration a turn at `high` spent 136 of 155 output tokens on reasoning and a turn at
`none` 0 on both of its requests. Through a capture proxy on a custom base URL `high` sent
`reasoning: {"enabled": true}`, `max_completion_tokens: 2048` and an image part, and `none` sent
`reasoning: {"enabled": false}`; an offline mock capture of the same row sent no reasoning field
and logged a failed catalog fetch. Everything else was validated
offline only (`openclaw config validate`, `models list` and request captures from a mock
server for most providers), never against the real provider. The `none` captures on a
2026.12.3 guest: qwen sent no `enable_thinking` without `reasoning: true` and `false` with
it; openai-response sent no `reasoning` field without it and `{"effort": "none"}` with it;
deepseek sent `thinking: {"type": "disabled"}` either way. Open points: whether an Azure
deployment accepts the `compat` `none` and xhigh levels; a gemini row on a non-default URL
(the google plugin gets no `baseUrl`, so the guest sends the row's key to Google's own
endpoint: a key meant for a gateway goes to Google); minimax (URL and vision ignored); the
levels of kimi, zhipu and baidu (documented, not sent); `max` in the openai-response compat
list (the audit validated none to xhigh); an effort-only declaration on an OpenRouter model id
the plugin resolves dynamically, which writes an entry without `input`; and an
openai-response, qwen or deepseek row saved with effort `none` on a model that does not
support reasoning (the guest now sends the explicit off signal, `reasoning: {"effort": "none"}`,
`enable_thinking: false` or `thinking: {"type": "disabled"}`, which such a model may reject;
the engine's own client sends the same fields).

The engine sets `tools.codeMode` to `{"enabled": true, "executor": "quickjs"}` for tool-capable embedded runs,
rather than relying on the model catalog's `auto` preference. Code Mode replaces Tool Search, not tool policy:
denials and session visibility still apply. `tools.toolSearch.exclude` remains for runs that use Tool Search.
On `arm64-openclaw:2026.12.14` the generated config passes `openclaw config validate` with `OPENCLAW_STATE_DIR`
set. See [guest session identity](shared-openclaw-runtime.md#guest-session-identity) for how the model calls
Knowledge and research tools and how the guest memory test checks session isolation.

Reload is asynchronous. In a 2026.12.14 guest, the first turn after replacing `tools.codeMode: false` still
offered Tool Search. After reload, the same conversation saved a fact through Code Mode and a new conversation
recalled it through Code Mode. Neither a new agent nor a manual restart was needed.

Skill Workshop is bundled and on: a skill it learns belongs to the agent, so on a shared agent a skill written from
one user's private conversation would be loaded by every user. `plugins.entries.skill-workshop.config.autonomous.mode`
is `"off"` (no background review, and per the plugin docs no cleanup of learned skills) and `skill_workshop` is in
`tools.deny`. Both are needed: in a guest lab the background review never ran for the engine's `hook` session keys,
even in mode `auto`, but mode `off` leaves the model's in-turn `skill_workshop` tool callable (and `/learn` reaches the
model only as text for that same tool), so the deny entry is what closes it. `enabled: false` would close every path
but also hides the skills already learned, so it is not used. The generated entry replaces any `skill-workshop`
entry a guest wrote, and `meta.migrations.skillWorkshopPlugin: true` travels with it because OpenClaw ignores the
entry without that marker. Skills a guest already learned stay untouched and visible: the engine never deletes or
hides them. No setting stops an agent with `exec` from writing a `SKILL.md` into the agent's `workshop-skills`
directory, which every later session of that agent loads.

OpenClaw 2026.12.6 moved personal-library authoring from `skill_workshop` to its own `skill_library` tool, which the
generated `tools.deny` lists too. The gateway's first boot adds the entry to an existing config by itself and records
`meta.migrations.skillLibraryToolSplit: true`, but the generated `tools` block replaces the guest's on every engine
write while that marker stays, so the gateway never adds the entry again (lab, 2026-12-09: before the engine's first
write `dispatch_action` answered `Unknown tool id: skill_library`; after it, and after a stop and start, `tool_search`
found the tool and `dispatch_action` reached its argument validation. A 2026.12.5 guest has the tool in every phase).

`intent` is in `tools.deny` because its reminders cross users. OpenClaw 2026.12.21 loads its memory-core plugin beside
Knowledge (2026.12.20 kept it off when Knowledge held the memory slot), and that plugin adds the tool: the model saves a
reminder with trigger words, and OpenClaw puts it into a later turn that contains one of them. A reminder belongs to the
agent and a sender, and OpenClaw sees every platform user as the same sender. In a lab guest on 2026.12.21 without the
entry (2026-12-26, mock provider) the tool refused to save in an ordinary chat turn (`authenticated channel and sender
identity is unavailable for this turn`), but a reminder saved in one user's goal turn was put into another user's goal
turn that named its trigger word, and `intent({ action: "list" })` showed it in another user's ordinary chat turn. With
the entry the model does not have the tool. 2026.12.20 does not have it either, so the entry does nothing on a guest that
has not been upgraded.

On a running guest these keys, like `gateway.controlUi.enabled`, hot-apply when the engine replaces
`openclaw.json`: no gateway restart (lab: same process, `RestartCount` 0). While a turn is in flight OpenClaw
defers the whole batch (the plugin entry waits for retained work) and applies it by itself once the guest is idle,
so a busy guest takes the new keys after its turn. The 2026.11.13 rollback image started with the generated config of
that time and passed its config validation. These labs ran with `tools.codeMode` set to `false`; the 2026.11.13 and
2026.12.1 images were not run with QuickJS.

Four more generated keys bound what an agent can open, schedule or spend in a 2 GiB guest; Swarm is left out on purpose
(below the list). With Code Mode off, the whole generated config validated with no warnings on 2026.12.1
and on the 2026.11.13 rollback image, and a 2026.11.13 guest started with it and answered a turn (lab). In OpenClaw's
reload table `skills` is a no-action row and `tools` and `agents.defaults` are hot rows, so none of the four should
restart a running gateway. The lab guests started with this config; none had it applied while running.

- `skills.entries` disables the bundled `control-ui` and `create-template` skills: the dashboard is off and
  create-template needs a person in the Control UI. Both images ship both, so the catalog drops from 70 to 68 skills.
  The generated entry wins over a guest entry of the same name.
- `tools.deny` gains `automations` and `sessions_create`. `automations` is the guest's cron tool on both images: a job an
  agent creates keeps firing on its own schedule and its result never reaches engine delivery. `sessions_create` opens a
  persistent visible session: in a real-provider run the user text `/new` made the model call it through
  `dispatch_action` and open a separate session nobody sees (the gateway's `/new` guard stops the command, not the
  model's reading). In a lab guest on 2026.12.1 without the entry Tool Search lists the tool and `dispatch_action`
  created an `agent:main:dashboard:<uuid>` session; with it the tool is not listed, `tool_describe` and
  `dispatch_action` both answer `Unknown tool id: sessions_create`, and no session is created. The engine opens its own
  sessions with the `sessions.create` RPC, not this tool, and in the lab its turn still opened its session and
  finished. Neither entry stops `exec` from running the `openclaw` CLI, and automations created before the pin keep
  running.
- `agents.defaults.subagents` is `maxSpawnDepth 1`, `maxChildrenPerAgent 2`, `maxConcurrent 2` and
  `runTimeoutSeconds 900` (OpenClaw defaults: depth 5, 5 children, 8 running, no timeout; 900 s is the engine's own run
  budget, a chat turn gets 840 s). In a lab guest a depth-1 child has no `sessions_spawn`, the third spawn in a session is
  refused naming `maxChildrenPerAgent`, and the timeout applies to a child that sets none (lab: 20 s ended the child with
  status `timeout`; 900 s itself was not run to expiry). These bounds do not cover Swarm collectors (next
  paragraph).
- `skills.limits.maxSkillsPromptChars` is 32000 (OpenClaw default 18000). Full descriptions for the 68 skills need
  21,000 to 22,500 characters, so at the default the first request carried shortened descriptions (mean 97 characters
  against 152, marked `compact format (descriptions shortened)`); at 32000 it lists them in full with about 30% spare.
  The skills block grows from 7,990 to 11,741 characters in every first request on 2026.12.1. A fit to the measured points
  (not run beyond 68 skills) puts the default at 17-character descriptions after about 30 more skills and the pin at full
  descriptions until about 100 skills.

Two OpenClaw 2026.12.18 defaults were decided separately. `agents.defaults.embeddedAgent.cyberFailover.mode` is pinned
to `off` (default `auto`): 2026.12.18 retries a request that the model refused for safety on the configured fallback
model and then prefers that model for the rest of the session, while with the pin the member sees the refusal of the
model they chose. 2026.12.17 knows the key, so a rollback image accepts the config, and a guest entry of the same name
loses. The pin does not touch the fallback for an unavailable model or a provider's own routing. Nor
does it hold back a safety refusal sent as HTTP 403, which is how xAI refuses according to public reports: OpenClaw
counts that as a rejected key, so the fallback model answers the turn (lab, 2026-12-30, a scripted xAI endpoint with
the fallback on another provider, on 2026.12.22 and 2026.12.23). Since 2026.12.23 the fallback also covers the summary
OpenClaw requests when a chat nears the context window during a turn: a summary request that fails on a rate limit, an
overload, a rejected key or a 403 goes to the fallback model with the chat history, one refused with `cyber_policy` or
a plain 400 does not (same day's lab).

`agents.defaults.compaction.idle` keeps OpenClaw's default (on). On 2026.12.18 a chat whose last request held at least
150,000 prompt tokens and whose prompt cache has expired sends the model a shortened view of its history (at most
64,000 bytes or 8% of the context window, whichever is smaller) with a pointer to `sessions_history` and
`sessions_search`. The transcript keeps everything. 2026.12.17 did this only on a model switch (both read from the
packages, not run). `false` would turn it off, and the idle summaries with it. Since 2026.12.21 the view may fill 8% of
the window (320,000 bytes for 1,000,000 tokens), after an expired cache and after a model switch alike, but older tool
calls and results are added only while it stays within 64,000 bytes, and a history above 64,000 bytes that holds them is
still shortened (read from the source, not run). The engine does not set `agents.defaults.contextHandoff`, whose
`maxBytes` would lower the 8% again.

Swarm is not pinned. The engine generates no `tools.swarm`, so `sessions_spawn` with `collect: true` works (lab,
2026.12.1: accepted; with `tools.swarm` set to `false` the same call is refused with `sessions_spawn parameter "collect"
requires tools.swarm.enabled=true`). Collectors that share a `groupId` follow OpenClaw's own Swarm cap, documented as 32
running. Collectors without a `groupId` ignore every cap above: each forms a group of its own, so neither the
per-session child cap nor a Swarm limit binds them. The lab ran eight ungrouped collectors at once on an idle 2 GiB
guest with the subagent bounds in place and the guest reached 96.0% of its memory limit (96.9% on OpenClaw's defaults)
with no OOM kill. More than eight, and children with real model contexts instead of the lab's small mock ones, were
not run. The owner chose to leave Swarm on knowing this, against the engineering recommendation, and the engine adds no
replacement cap: no engine setting bounds an agent that fans out collectors without a `groupId`.

The engine rewrites `tools`, `agents.defaults.subagents` and that one `skills.limits` key on each config write, so a guest
value there is dropped (a guest `tools.swarm` at the top level goes with the rest of `tools`; checked with the merge
function). These are defaults, not a lock: `agents.entries.<id>.subagents` and `agents.entries.<id>.tools.swarm` stay
guest-owned, so an agent that edits its own config can override them (a per-agent `tools.swarm` survives the merge), and
work started through `exec` is not governed by any of them.

MCP servers added or removed on a running guest (`agent_mcp_sync`, an atomic replace of `openclaw.json`) also
hot-apply without a restart, as recorded with Code Mode off. OpenClaw freezes each session's tool definitions at its
first request, but MCP tools then sat behind Tool Search (`tools.toolSearch.exclude` names only non-MCP tools), so a
session that already had a turn received the new catalog as an appended `System prompt update.` item and called the
tool through `dispatch_action`; a removed server's tool id then answered "Unknown tool id". Under Code Mode the model
reaches MCP tools through the `MCP` namespace and `catalog.search(...)`. Every conversation that uses an MCP
tool starts its own stdio process for the server, so memory use grows with the number of concurrent conversations
on a 2 GiB guest.

### Optional latency experiments

These settings default to `None` (unset), generating no experiment values on a
fresh configuration. Changes are applied when the engine next writes the guest
config; ordinary reuse alone does not rewrite it. Existing guest-owned
`thinkingDefault` and bootstrap limits survive when the corresponding setting
is unset. An explicit setting overrides the guest value. Unsetting it later
preserves the last guest customization, including a value previously generated
by the experiment. To reset to the OpenClaw default, unset the setting and remove
that field from the guest's `agents.defaults`; no provenance is tracked. Model
aliases and their params retain their existing platform ownership, so unsetting
cache retention removes the generated cache param on the next config write.

| Setting | Generated path and accepted values |
|---|---|
| `OPENCLAW_THINKING_DEFAULT` | `agents.defaults.thinkingDefault`: `off`, `minimal`, `low`, `medium`, `high`, `xhigh`, `adaptive`, `max`, `ultra`; model support varies. OpenClaw 2026.12.10's `persistent` (GPT-6.3 Astra on direct OpenAI Responses or Codex only) is not accepted |
| `OPENCLAW_ANTHROPIC_CACHE_RETENTION` | Assigned direct Anthropic and Anthropic Vertex `agents.defaults.models[ref].params.cacheRetention`: `long` (one-hour cache TTL; cache writes can cost more) |
| `OPENCLAW_BOOTSTRAP_MAX_CHARS` | `agents.defaults.bootstrapMaxChars`: positive integer, per-file cap (OpenClaw default 20000) |
| `OPENCLAW_BOOTSTRAP_TOTAL_MAX_CHARS` | `agents.defaults.bootstrapTotalMaxChars`: positive integer, total cap (OpenClaw default 60000) |

OpenClaw 2026.12.14 can bill for an idle summary even if nobody returns to the
conversation. With prompt cache keep-warm and built-in compaction enabled,
eligible prompts of at least 150,000 tokens get a summary after two prewarms.
Direct chats using Knowledge skip this step. To keep prewarming but opt out of
summaries on a 2026.12.14 guest, set `agents.defaults.compaction.idle` to `false`
in its `openclaw.json`. The engine preserves this guest setting; it does not
write the new key into configs shared with older images.

Smaller bootstrap limits can reduce context and latency but truncate agent instructions.
Measure quality and latency before enabling these experiments. OpenClaw 2026.11.1's
closed Gateway `agent` request schema does not accept `fastMode`, so no fast-mode
setting is emitted for this transport. These fields were validated against the
installed `arm64-openclaw:2026.11.1` schema in disposable containers with no
network. Schema acceptance does not establish a latency improvement; live A/B
measurements remain required before choosing deployment values.

Personal WhatsApp collects bursts for `WHATSAPP_PERSONAL_BURST_QUIET_SECONDS`
(default 2 seconds) after the last message, bounded by
`WHATSAPP_PERSONAL_BURST_MAX_SECONDS` (default 5 seconds) from the first. Lower
windows can reduce waiting latency but split bursts into more turns; higher windows
combine more messages at the cost of delay. The quiet window cannot exceed the max.

[Port allocation](../app/services/guest_ports.py) prefers the persisted port when
it is in the inclusive `18789..28788` range, then uses distinct random candidates.
There are at most **eight total creation attempts**, not eight retries after the
first. Only recognized bind conflicts (`port is already allocated` or
`address already in use`) retry; owned partial guests are cleaned up between
attempts. Other Docker errors or exhausted candidates fail the start.

Authenticated callers with agent management access use
`POST /api/agents/{id}/start` and `POST /api/agents/{id}/stop` through
[lifecycle orchestration](../app/services/agent_lifecycle.py). `/start` answers 202 once the
start is accepted (see [Ownership And Replacement](#ownership-and-replacement)), so it
refuses only what needs no Docker work and records every later failure on the start
operation instead of answering it. The recovery endpoint
[`/start-new-container`](#lost-guest-recovery) refuses synchronously only what its task finds before it
begins the start operation (the refusals below and the inspection row) and, like `/start`, records every
later failure on the operation instead of answering it:

| Failure | HTTP outcome and retained state |
|---|---|
| No manage access | 403; no start (`/start`, `/start-new-container`, `/stop`) |
| Setup incomplete | 409 with detail "Agent setup is incomplete" from the route, or 409 `guest_setup_incomplete` when the check under the lock finds it; no start |
| Current agent/creator/tenant is ineligible | 409 `guest_start_ineligible`; no new start operation |
| OpenClaw update in progress | 409 `openclaw_update_in_progress`; no start |
| Second `/start` while a start holds the lock | Its 1 s lock wait times out: 202 with the same pending operation when that operation has `next_retry_at` set, else 409 `agent_workspace_busy` (a parked operation, or another lock holder such as a stop) |
| Preparation, admission, ownership, readiness or publication failure of `/start` | No HTTP outcome, the 202 is already sent: recorded on the operation as `last_failure_code`, with the same retry schedule and parking as a reconciler start (the route task and the reconciler share one exception ladder, `run_start_operation`) |
| Stop pressed while a `/start` runs | The stop's cancel commits, then it answers 409 `agent_workspace_busy` while the start holds the lock; the start ends at its next checkpoint (cancelled, candidate stopped, `cleanup_complete`) with no failure code and no retry |
| Stop pressed while a `/start-new-container` task runs | As for `/start`: the stop's cancel commits, then it answers 409 `agent_workspace_busy` while the task holds the lock; the task ends at its next checkpoint with no failure code and no retry. Before the pin clear it drops the snapshot it took, if any, and leaves the pin; after the pin clear it rolls back: removes the writer, restores the snapshot, re-pins (committed), then drops the discarded state |
| Agent stops qualifying mid-start (expiry, disable, transfer) | Neither start route has an HTTP outcome (both answered 202); the operation is cancelled and a candidate it created is stopped; no failure code, no retry; a recovery that had cleared the pin rolls back as for a stop |
| `/start-new-container`: guest or image inspection, or ownership refusal, before the answer | 502 `guest_start_failed`; nothing begun, no snapshot, the pin untouched |
| `/start-new-container`: preparation, admission, ownership, readiness or publication failure of the start itself | No HTTP outcome, the 202 is already sent: recorded as `last_failure_code` like a `/start` failure, with the same retry schedule and parking. The recovery goes forward only: the guest, the cleared pin and the snapshot stay and nothing is restored or re-pinned; the next click (guest present, no pin, snapshot present) is a plain start on the same operation, and a published start drops the snapshot |
| `/start-new-container`: start cannot publish its result while its operation is still active | No HTTP outcome: `publication_failed` is recorded and the reconciler retries on its schedule and resolves the pending intent against current eligibility |
| Engine drains during a `/start-new-container` task | No HTTP outcome; no attempt is spent (one already reserved is refunded) and nothing is restored. After the pin clear the guest, the cleared pin and the snapshot stay and the next process's reconciler resumes the start; before it the original pin stays, with the snapshot if it was already taken, and the operation waits for the next click, because the reconciler's plain start meets the stale pin |
| `/start-new-container` the drain could not schedule, or whose task did not begin the operation within 10 s | 503 `guest_start_unavailable` (it replaces `guest_start_deferred`, which no longer exists); a task that had not reached the begin step begins nothing, and one already inside it goes on without the request |
| `/start-new-container`: the snapshot cannot be taken after the answer (no space, directory not measurable in time) | Recorded as `configuration_failed`, so the operation parks (`next_retry_at` null); the pin is untouched and the staging directory is removed |
| `/start-new-container` pressed while its task holds the lock | 202 with the same pending operation when it has `next_retry_at` set (no second execution), else 409 `agent_workspace_busy` |
| Manager stop returns `False` | 502 `guest_stop_failed`; `stopped` intent is persisted with the reference retained for the existing worker retry |

Start intent is committed independently in `agent_start_operations` before Docker
work, while holding the per-agent flock. Candidate observation and final runtime
publication also use explicit transactions, not a request rollback as a cleanup
mechanism. Publication compares the operation, expected runtime, owner and tenant
and rechecks eligibility. An outer request rollback or lost commit acknowledgement
does not erase committed intent or prove that publication failed.

The required worker-owned [start reconciler](../app/services/agent_start_reconciler.py)
selects at most eight due starts and a separate batch of at most eight cancelled
operations needing cleanup per scan. Its loop has at most four operations in
flight, starts and cleanups together, and a slow start does not hold up later
scans. A scan waits at most ten seconds for its work before the pause of ten
seconds. The next one fills the free lanes (a lane is one place for an operation
of this loop, not a thread of the guest Docker lane): it skips agents that are
still in flight and reads the rows that got no lane again. A slow start is never
cancelled to free its lane. Requested starts and restarts for a login import take
no lane and are not counted. The reconciler
rechecks due state under the per-agent flock and reuses the same ensure-running
path after a crash or failed attempt. Stop, expiry, disable, ownership transfer
and deletion supersede start intent; recovery must not revive an ineligible agent.
Cancelled-operation cleanup stops only an exactly owned candidate tied to that
operation, not an unrelated replacement. This is pending-intent replay, not a
general auto-restart policy. A failed readiness check quiesces a newly created
guest; it does not destroy an existing one to retry.

A new agent's first start is queued by setup. When required setup succeeds for an
agent that has never had a container (`idle` as creation records it, or
`creating` after a setup retry), the transaction that clears `setup_pending` and
records `idle` also commits start intent through the same eligibility check as an
explicit start, and the reconciler starts the guest on its next pass without any
request. That intent has the same retry schedule, failure codes, Stop cancellation
and explicit-Start retry as any other. A failed setup gets no intent, and Start
keeps refusing it with 409 (detail "Agent setup is incomplete") until a setup retry succeeds,
which then queues the start as above. An agent stopped during setup or that
already has a container keeps its status and needs a manual Start. An ineligible
agent (expired, inactive creator, identity or company, tenant mismatch, pending
transfer cleanup) gets no intent, and an explicit Start returns 409
`guest_start_ineligible` until that condition is resolved.

[Retry metadata](../app/dao/agent_start_retry_dao.py) lives in
`agent_start_retry_metadata`, keyed by operation UUID. Before Docker work, an
independent transaction records the attempt and reserves `next_retry_at` using
database time: **10, 20, 40, 80, 160, then 300 seconds**, capped at 300 for later
attempts. An attempt count records a reservation, not proof that Docker completed
a call. Success or cancellation clears scheduling transactionally; replacement or
deletion of the operation prunes its old metadata.

Safe `last_failure_code` values are `capacity_exceeded`, `configuration_failed`,
`readiness_failed`, `ownership_conflict`, `runtime_failed`, `publication_failed`
and `upgrade_in_progress`. Configuration and ownership refusals leave the operation
pending with `next_retry_at: null` for operator intervention, rather than automatic
retries. Inspect and resolve the configuration or ownership conflict before an
explicit `POST /api/agents/{id}/start`; do not bypass ownership checks by pruning
containers by name. Explicit start may retry the same pending operation immediately
without waiting for its schedule or clearing its history. An active upgrade
defers intent by ten seconds without incrementing attempts or calling Docker;
the scan can continue with other agents. Lock contention also defers work without
an attempt. Other retryable failures retain the reserved schedule.

At shutdown (`Runtime.begin_drain`, run when SIGTERM starts the lifespan shutdown) a start
that has not published yields instead of failing, and no new `last_failure_code` exists for
it. `guest_admission.yield_guest_starts` sets a flag: the next start checkpoint, a readiness
poll included, raises a yield (a stop or ineligibility found at the same checkpoint wins),
and a failure the start would record after the flag is set becomes a yield too, so nothing
is recorded whatever ended the start (a readiness poll, closed Docker capacity). The yield
refunds the attempt (`attempts` less one, never below zero), sets `next_retry_at` to now and
leaves the guest as it is; the log says `Pending guest start for agent <id> yielded to the
next process`. The next process resumes the operation on its first reconciler pass and adopts
the running guest. A requested `/start` or `/start-new-container` is a route background task that the shutdown drains
first (the recovery's task yields at its next checkpoint like a start's). A `/start-new-container`
the shutdown refused to schedule answers 503 `guest_start_unavailable`; `guest_start_deferred` no
longer exists. `Runtime.start` reopens the
flag. The engine container's stop timeout (115 s by default) is unchanged, and
`start-from-docker.sh` stops a previous engine container with `docker stop -t` of that same value
before it removes it, so a redeploy delivers SIGTERM and the yield can run. Measured with the
engine as a host process (uvicorn 0.55.0, HTTP grace 30 s, cleanup budget 75 s) and the
2026.12.1 guest image: the process exited 0.9 s (guest paused to hold readiness open) and 2.0
s after SIGTERM with the operation pending, its attempt refunded and no failure code, and the
next process published `running` about 3 to 8 s after its boot on the same container without a
request. Without the yield, with the guest paused past the grace, the held request was
cancelled after 30 s, the process exited 30.2 s after SIGTERM and the start was abandoned with
its attempt consumed and no failure recorded. SIGKILL bypasses the yield (for example
`docker rm -f`; `start-from-docker.sh` stops the previous engine container with `docker stop -t`
first, while the web launchers still use `rm -f` alone): the attempt stays consumed, and the next
process waits for the reserved backoff (10 s after a first attempt) and adopts the same guest
(host process killed with SIGKILL, same image, one guest left). Measured with throwaway containers
from the engine image on Docker Desktop for macOS (`tini -s`, `entrypoint.sh`, `gosu`, `bash -c`,
`PROCESS_ROLE=worker`, a START_COMMAND that traps TERM): the launcher's block
(`docker stop -t 115`, then `rm -f`), extracted from the script, reached the point of the new
`docker run` in 5 of 5 runs for a plain container and 5 of 5 for a `--rm` container, each
throwaway container exited 0 after writing its trap file, and a plain `rm -f` gave 137 and no
file. Not measured: the launcher run as a whole, the uvicorn drain inside the engine image, the
115 s window and the escalation to SIGKILL, a START_COMMAND that forks a nested bash, and the wait
for a `--rm` container that is still being removed (`ENGINE_REMOVAL_WAIT_SECONDS`), which did not
trigger in 15 live runs and is covered by fake-docker tests only. A graceful SIGTERM exit reports
signal 15 (143 as a container exit code) because uvicorn re-raises the captured signal; it is not
a crash. Engine logs need `PYTHONUNBUFFERED=1` (the image sets it): a process started without it
loses its buffered log on any signal exit.

`/start-new-container` was measured the same way, with a 1.25 GiB agent directory whose snapshot copy takes
18.5 s. SIGTERM while the recovery's start waits for readiness (guest paused) exits 2.05 s after the signal
with the operation pending, its attempt refunded, the pin cleared and the snapshot kept; the next process
resumes it. SIGTERM late in the copy (at 90 % of it) exits after 1.8 s: the copy finishes inside the drain
and the start yields at the checkpoint after it, leaving the committed snapshot, the original pin and a
pending operation that was never reserved. SIGTERM early in the copy (about 2 s in) exits after 10.9 s: the
copy runs in a thread that cannot be interrupted, the background-task drain gives up on it after 6 s
(`Background task drain timed out; cancelling 1 owned tasks`) and the shutdown abandons the task at its
deadline, about 11 s after the signal; only the partial `.tmp` staging remains, with the original pin and a
pending operation that was never reserved, and the next recovery's leftover drop removes the staging. A
SIGKILL at the points measured leaves the states of the crash-point table under
[lost-guest recovery](#lost-guest-recovery).

Stop cancels start intent and commits its runtime outcome inside the per-agent
flock before returning a manager-result failure. A 502 does not roll back that
durable stop intent. See [Stopping A Start In Progress](#stopping-a-start-in-progress)
for a stop that arrives while a start holds the flock. A missing guest can be a successful stop. The explicit
no-Docker compatibility path records `idle` without reporting a failed start; it
does not prove that a container was created. A published `running` result proves
the bounded readiness check passed, not that the application will stay healthy.

### Stopping A Start In Progress

A start holds the per-agent flock for its whole run, and cancelling its task does not
stop it (start sections drain on cancellation; a requested `/start` runs as a route
background task and a reconciler start in the worker process). So
[Stop](../app/services/agent_lifecycle.py) first runs its
refusal checks (an active OpenClaw upgrade, pending company-transfer cleanup), then
commits the cancel to `agent_start_operations` **before** waiting for the flock, and
cancels again once it holds it. A refused stop cancels nothing. While the start still holds
the flock, the stop's own wait for it times out after one second and answers 409
`agent_workspace_busy`; the committed cancel still ends the start at its next checkpoint, so
a client that gets that answer reads the lifecycle start state (`cancelled`) to tell it from
a refusal.

The start notices at its next checkpoint, a read-only
[probe](../app/services/agent_start_store.py) of the same condition publication
checks (pending operation, same creator, tenant and expected container, current
eligibility) taken without row locks:

- before the image pull, so a stopped start does not begin one;
- on entry to [admission](../app/services/guest_admission.py), whether or not
  aggregate admission is on, and between bounded one-second waits for the
  `_guest_admission` lock;
- after workspace state is prepared, as the last check before Docker creates a
  container;
- when the resume is recorded, which refuses a cancelled or replaced operation;
- on each [readiness](../app/services/guest_readiness.py) poll, reported apart from a
  failed or timed-out probe.

A probe that cannot read the database logs a warning and lets the start go on to its
next checkpoint; publication still checks the operation under its row lock.

A cancelled or replaced operation ends the start, and so does an agent that stopped
qualifying (expiry, deactivation, transfer), also when publication is refused for either
reason. A requested `/start` or `/start-new-container` already answered 202, so it ends silently. A recovery that had
cleared the pin then removes its writer, restores the snapshot, re-pins and drops the discarded state; one
that had not drops its own snapshot and leaves the pin. No container is created after
the stop is seen. A candidate the start created is stopped, and cancelled-start cleanup
stops only the exactly owned candidate. Nothing is recorded as a failure and nothing is
retried; `run_start_operation` logs the outcome at info level. The stop then takes the
flock and stops the guest as usual.

These steps are not preemptible, so a stop waits for the one in progress: an image
pull (up to `OPENCLAW_GUEST_IMAGE_PULL_TIMEOUT_SECONDS`), a single Docker CLI call
(bounded by its own deadline), materializing workspace state, and a running OpenClaw
upgrade cutover, which Stop refuses outright. Lock order is unchanged: the per-agent
flock, then `_guest_admission`.

## Required Setup And Skill Snapshots

[Creation](../app/services/agent_setup.py) persists required setup inputs in the
same transaction as the agent. Skill selection and final file reads are scoped to
the destination agent's tenant: global plus that tenant, or global only when the
agent has no tenant, including platform-admin creation. Explicit unavailable IDs
fail with 422 `agent_setup_skill_unavailable`. For a shared destination folder,
tenant implicit selection overrides global implicit selection, and explicit
selection overrides implicit selection. Duplicate explicit destination folders
fail with 422 `agent_setup_skill_folder_conflict`. See the
[resolver](../app/services/agent_setup_skills.py) and
[scoped queries](../app/dao/provisioning_skill_dao.py).

Setup snapshots the selected skill file bytes and rendered agent files for replay;
a retry does not select again from a changed skill catalog. Required execution
writes the gateway key, missing files and the tenant setup hook. It does not start
a container itself (success queues the first start, described above) or run
optional MCP imports. An optional integration warning cannot hold required setup
pending.

Managers use `GET /api/agents/{id}/setup` for safe `setup_pending`, `state`,
`failure_code` and `retryable` fields, and `POST /api/agents/{id}/setup/retry` to
retry eligible failed setup (202). Pending, running, completed or unrecoverable
setup returns 409 `agent_setup_not_retryable`; retry never steals a running claim,
even if its lease has expired. The setup worker owns lease recovery. Old claim
tokens cannot publish after a new attempt. Successful setup clears `setup_pending`
and persisted replay inputs, including the encrypted gateway key; a newly created
agent without a container becomes `idle`, and in the same transaction its first
start is queued if the agent is still eligible.

Both endpoints freshly check manage access and current principal/tenant state.
Retry reauthorizes after waiting for the per-agent flock, then acquires its
transactional row locks. The self-prefixed setup router must not inherit the
request-wide CRUD dependency: the service owns explicit transaction boundaries
and lock ordering. Status never exposes replay files, credentials or raw errors.

## Optional MCP Warnings And Exact-Server Retry

Creation also seeds `agent_setup_mcp_work` for captured template server IDs,
keyed by `(agent_id, server_id)`. A worker loop of its own (`agent_setup_mcp`)
services this durable queue, one import at a time, so a slow registry delays only
optional tools while the `agent_setup` loop goes on with required setups. Optional
imports become eligible only after required
setup succeeds, with captured ownership/tenant, current owner/identity/tenant
activity, expiry, transfer and active-upgrade checks. Claims are leased; pending
work and expired running claims can be recovered after worker restart. Old claims
cannot publish after losing ownership or eligibility.

An import holds the per-agent workspace lock in two short sections, one around the
check of its claim and one around publishing. The registry requests between them
run without the lock and without a database transaction, so the agent can take file
writes, starts and stops meanwhile. The second section checks claim, lease, owner,
tenant, transfer and upgrade again before it publishes; if an upgrade is active
then, the claim is released and the import runs again after the upgrade. The
registry requests of one import have 120 seconds in total
(`IMPORT_DEADLINE_SECONDS`). A timeout is recorded as `import_failed`, which can be
retried. See the
[queue DAO](../app/dao/agent_setup_mcp_dao.py) and
[worker](../app/services/agent_setup_mcp_worker.py).

Each recorded result exposes only `server_id`, `state`
(`pending|running|succeeded|warning`), nullable `warning_code`, `attempts` and
`retryable`. Warnings persist across restarts and wait for explicit retry. The
[importer](../app/services/smithery_import.py) reports these safe codes:

| Warning | Meaning |
|---|---|
| `missing_credentials` | No usable configured credential |
| `authorization_required` | Provider authorization is needed; retry alone does not complete it |
| `unsupported_remote_transport` | The server is not available through the supported remote import path; not retryable |
| `connection_failed` | Provider connection failed |
| `tools_unverified` | Live tool discovery did not yield verified tools |
| `import_failed` | Import could not be completed, or its registry requests ran past 120 seconds |

The durable record contains no raw exceptions, authorization URLs or secrets.
Saved connection/configuration is reused when available. Managers retry exactly
one recorded server with `POST /api/agents/{agent_id}/setup/mcp-retry` and body
`{"server_id":"<exact-server-id>"}`; qualified IDs containing `/` belong in this
body, not a path segment. The [endpoint](../app/api/agent_setup_mcp.py) returns 202
and that server's safe status when queued or already pending/running. It never
steals a running claim; the worker owns lease recovery.

Retry freshly authorizes manage access before and after the workspace flock and
checks current principal, captured owner/tenant, completed required setup and
upgrade exclusion. Unknown servers return 404 `agent_setup_mcp_unknown_server`;
ineligible work returns 409 `agent_setup_mcp_ineligible`; succeeded work and
`unsupported_remote_transport` return 409 `agent_setup_mcp_not_retryable`.
An active upgrade returns 409 `openclaw_update_in_progress`. Retrying one warning
does not replay successful integrations, required files/hooks, gateway keys or
container start. See [retry orchestration](../app/services/agent_setup_mcp.py).

## Recorded Lifecycle State

`GET /api/agents/{agent_id}/lifecycle` freshly checks the caller's principal,
tenant activity and manage access. Its
[projection](../app/services/agent_lifecycle_projection.py) reads the database
only: no Docker probes, repair or readiness observations. The
[response](../app/schemas/agent_lifecycle.py) contains:

| Field | Recorded meaning |
|---|---|
| `as_of` | UTC database-clock projection time, not a container observation time or an atomic live-state guarantee |
| `runtime` | `recorded_status`, nullable `recorded_container_id` |
| `setup` | Existing four-field setup status described above |
| `start` | Nullable object: `operation_id`, `state` (`pending`, `succeeded` or `cancelled`), `attempts`, nullable `last_attempt_at`, `next_retry_at`, `last_failure_code` |
| `optional_mcp` | Recorded server results described above; an empty list means no recorded outcomes, not proven success |
| `upgrade` | Existing safe `AgentUpdate` notice/run projection from [upgrade operations](openclaw-updates.md) |
| `availability` | `policy_eligible`, `blocking_codes`, `can_start`, `can_retry_setup`, `can_retry_mcp` |

Policy blocking codes are `expired`, `owner_inactive`, `identity_inactive`,
`tenant_inactive`, `owner_tenant_changed` and `transfer_pending`. Operational
codes add `setup_pending`, `runtime_stopped`, `runtime_not_running`,
`upgrade_in_progress`, `upgrade_required` and `workspace_disk_exceeded` (the last
measurement is over the [workspace disk quota](#workspace-disk-quota); informational,
it does not change `can_start`). `policy_eligible` covers only the
policy checks. `can_start` also requires completed setup and no active upgrade;
it can be true for a stopped runtime or an outstanding mandatory notice.
`can_retry_setup` requires retryable required setup, while `can_retry_mcp` requires
a retryable recorded server; both require policy eligibility and no active
upgrade. These capabilities do not guarantee admission, Docker availability or
readiness, and mutation endpoints recheck authorization.

## New Work Versus Manual Stop

At [new-work boundaries](../app/services/agent_work_eligibility.py), effective
expiry is `is_expired` or `expires_at <= now`, including timestamp equality.
Fresh owner, identity and tenant activity, owner/agent tenant consistency and
pending transfer cleanup are checked independently of the runtime status.
Channel acceptance checks before new quota/transcript/enqueue work; routing,
native claim/execution and trigger invocation/delivery recheck before their next work
boundary. These checks do not force interruption of side effects already running.

Manual Stop retains its existing queue semantics. An otherwise eligible stopped
agent can still accept queued work; `runtime_stopped` in the lifecycle projection
does not itself make `policy_eligible` false. Stop is durable runtime intent, not
an account disable or a new paused state. Replays of an already committed matching
channel receipt remain idempotent and do not create new work.

## Encryption Keys And Credential Recovery

Keep `SECRET_KEY` stable and shared by all engine API/worker processes that read
or write encrypted payloads, and retain it securely with database recovery
material. [Required setup](../app/services/agent_setup.py) encrypts its replay
gateway key with `SECRET_KEY`. Other consumers include encrypted
[LLM keys](../app/services/llm/utils.py), [tool credentials](../app/services/tool_config.py)
and [gogcli passwords/credential snapshots](../app/services/gogcli_persistence.py). In
[security helpers](../app/core/security.py), encryption/decryption uses this
single key; `JWT_SECRET_KEY` is a separate JWT signing/verification setting and
cannot decrypt those payloads.

If `SECRET_KEY` was accidentally changed, restore the **original key** consistently
to the processes using the stored ciphertext before retrying required setup or
credential restore. Retrying with a replacement key does not recover old inputs.
Intentional rotation needs an inventory of every encrypted payload and a reviewed,
tested re-encryption procedure with the old key, or credential replacement /
reauthentication through each affected feature's supported flow. There is no
automatic dual-key fallback, bulk re-encryption command or automatic recovery
implementation to rely on. Without the original key, retained ciphertext is not
a credential backup that can be decrypted with a new key.

Ordinary public agent and collaboration responses expose `has_api_key`, never
`api_key_hash`; internal hash authentication/persistence remains. The raw creation
`api_key` appears only in the creation response, not subsequent reads, setup,
retry or lifecycle responses. The separate explicit
`POST /api/agents/{id}/api-key` operation mints and returns a **new** key; it does
not retrieve the creation key. See [agent routes](../app/api/agents.py) and
[response schemas](../app/schemas/collaboration_response_agents.py).

## Schema Prerequisites

Provision `agent_setups`, `agent_start_operations`, `agent_deletion_cleanup` and its
`agent_deletion_history`, plus the additive `agent_start_retry_metadata` and `agent_setup_mcp_work` tables
from [the schema baseline](../scripts/schema_baseline.sql), before deploying API
and worker code that uses them. Include the associated constraints/indexes and
`agent_start_retry_state_changed` trigger with its
`sync_agent_start_retry_metadata` function; the table names alone are not the
complete prerequisite. The baseline creates missing workspace quota
(`agent_workspace_usage`, cascading from `agents`) and resource-pressure
(`agent_resource_pressure_episodes`, cascading from `tenants`) tables.
[Bootstrap](../app/scripts/AGENTS.md#supported-legacy-upgrades) also upgrades an
existing legacy workspace quota table in place: it preserves measurements, makes
`measured_at` nullable, and adds the walk-failure and remeasure-request timestamps. It also
moves a deletion cleanup that keeps its history inline into `agent_deletion_history` pieces
(see [Durable Deletion Cleanup](#durable-deletion-cleanup)).
Upgrade notice/run tables and `agents.openclaw_image_id`
have [additional deployment requirements](openclaw-updates.md#existing-installations-deployment-warning).

Schema initialization belongs to [bootstrap](../app/scripts/bootstrap_db.py), not
process lifespan. The baseline is rerunnable and upgrades only the specific
[supported legacy shapes](../app/scripts/AGENTS.md#supported-legacy-upgrades).
Other schema differences still need operator-coordinated provisioning before
starting the affected API or workers.

## Durable Deletion Cleanup

Deletion freezes the workspace path, archive destination and task history into
`agent_deletion_cleanup` in the same transaction that deletes agent records. The freeze
locks the agent row, so no task can be added, and then the agent's task rows (one statement,
in id order, that returns a count and no row), so no log can be added to a task and no task
changed before the cascade deletes them; several agents are frozen in id order, like the
tenant cascade. The history is read by the statement after those locks, so it holds
whatever a writer that held one of the rows committed first. The freeze is idempotent:
freezing an agent twice adds nothing and locks no task row. The history is the JSON the former
single export statement produced (the agent's tasks and their logs, ties broken by id,
byte for byte), but it is cut in SQL into numbered pieces of at most 65,536 bytes in
`agent_deletion_history` (`seq` from 1, a `CHECK` on the bound, deleted with their job),
so neither the engine nor the database client ever holds it whole; the job row keeps only
the piece and byte totals. A transaction that aborts leaves neither job nor pieces. The
outbox intentionally has no agent/user/tenant foreign keys, so cleanup remains
discoverable after those records disappear. A post-commit callback accelerates cleanup
but is not its only owner: the existing stopped-container worker also
[replays the outbox](../app/services/agent_deletion_cleanup.py).

Cleanup holds the per-agent flock and confirms removal of owned guest writers
before archiving. Docker unavailability, incomplete removal or ownership refusal
retains the workspace and pending job for retry. Attempts and the last error are
persisted; database deletion success does not imply runtime cleanup is complete.

The archive is published at `<STORAGE_LOCAL_ROOT or AGENT_DATA_DIR>/_archived/<id>_deleted`
by moving the workspace, never before every owned guest is removed: a renamed directory
keeps the inode a live guest could still write. The file work runs on the guest I/O lane
(`GUEST_IO_LANE`): a full or closed lane leaves the job pending without recording an
error, and a cancelled cleanup keeps the workspace lock until the lane thread returns. The
history is read back from the database one page of at most 64 pieces at a time, by
requests the lane thread makes of the event loop, so no connection or transaction is held
across disk I/O; a stopped loop or a page that does not arrive fails the publication
instead of parking the thread.

Ownership comes first. The cleanup writes a claim file `.<id>_deleted.claim` beside the
archive (it holds the agent id), fsyncs it and `_archived/`, and only then stages
anything: the workspace is renamed into `.<id>_deleted.pending`, the frozen
`task_history.json`, streamed piece by piece and fsynced, and a deletion identity marker
are written inside it, staging is fsynced and renamed to the archive, `_archived/` is
fsynced and the claim removed, so deleting an agent needs no free space for a second copy
of it. A staging path that is a link, is not a directory or has no complete claim of this
job is somebody else's: the job fails, with or without the workspace, and the path is
neither removed nor adopted. Only a rename that fails with `EXDEV` (the workspace and
`_archived/` on different filesystems or mounts) copies, and a copied source is removed
only after the archive is published.

Disk room is reserved once per publication with `reserve_headroom` (see
[headroom](agent-state-snapshots.md#host-disk-headroom)): the frozen history, which every
publication writes, whether it renames in place, resumes or copies, and on an `EXDEV`
copy also the workspace, measured without following symlinks and added when the rename
fails. The reservation shrinks to the history once the copy has landed and by each history
page once it is flushed to the file, and is given back after the archive is published. A
rename in place, reading a published archive back, the claim and marker files and archive
expiry reserve nothing. A host disk without its headroom on top of the reservation fails
the pass with `ENOSPC` and leaves no claim, staging or copy; the job stays pending and
the source workspace untouched.

Retry resumes from what it finds, without a second archive: staging this job claimed and
no source is the renamed workspace, the only copy, and is published, never deleted;
claimed staging beside the source can only be an interrupted copy and is discarded first;
a published archive only has its leftover claim and a source that still exists removed. An
existing conflicting archive (another identity or another history) fails rather than being
overwritten. The outbox completes only after cleanup succeeds, and completing deletes the
history pieces and keeps their totals. With an S3 primary, cleanup then deletes the agent's
state snapshots; a busy snapshot flock or a storage error keeps the job pending
([agent-state-snapshots.md](agent-state-snapshots.md#deletion-and-company-transfer)).

A release from before the claim existed leaves a `.<id>_deleted.pending` directory with no
claim when it stops between staging and publication. This release refuses it like any other
unclaimed staging: the job stays pending with `Deleted-agent staging path was not claimed by
this cleanup` as its error, and the directory is neither removed nor adopted. Best let
pending cleanups finish before upgrading: no `agent_deletion_cleanup` row outside
`completed`, and nothing from `find <_archived> -maxdepth 1 -name '.*.pending'`. If one is
left, check that its agent's job is not completed and that the directory is that agent's
workspace, then write the agent id (36 characters, no newline) beside it with
`printf '%s' <id> > .<id>_deleted.claim`. The next pass discards the directory when the
workspace still exists (an interrupted copy) and publishes it as the renamed workspace, the
only copy, when it does not. Never rename it to the archive path by hand: an archive without
its job's identity marker and `task_history.json` is refused as a conflicting archive.

Bootstrap upgrades the one older shape in place ([supported legacy
upgrades](../app/scripts/AGENTS.md#supported-legacy-upgrades)): a job that kept its history
as a `task_history` text column has it cut into pieces and the column dropped, unless the job
is completed (its archive holds the history). Outstanding jobs lose nothing and a rerun
changes nothing. Stop older engine processes before bootstrapping; a deletion they start
would fail on the dropped column.

Archives are kept forever unless `AGENT_DELETION_ARCHIVE_RETENTION_DAYS` is set (default 0;
1 to 6 are rejected at settings load, because the archive is the deleted agent's only
copy). Each deletion-cleanup pass of the stopped-container worker then takes at most 20
completed jobs whose `completed_at` is older than the window, oldest first, and for each,
under its agent's setup lock taken without waiting and on the guest I/O lane (a refused
lane ends the pass and keeps archive and job), renames the archive to
`.<id>_deleted.expiring`, removes it and deletes the job, so a removal cut short is
finished by a later pass. Age is always the job's `completed_at`, never a modification
time: a renamed workspace keeps the times it had. A job that is not completed, its
workspace and anything it already published are never touched, and a directory at the
archive path without this agent's identity marker is left in place with a warning.

## Reconciliation And Safe Observations

When agents are due for a stop, each pass of the existing
[stopped-container worker](../app/services/agent_stops.py) lists the guests once
before its stops, by the agent owner label alone, and skips the agents whose guests
are all down. An agent is skipped only if its recorded container is in the listing
under its own label and every guest listed for it is `created`, `exited` or `dead`
and reported as neither running, paused nor restarting. The listing is one
`docker container list` plus one batch `docker container inspect` per 100
containers, however many agents are stopped. A recorded container that is not in
the listing can be gone or carry another owner's label, so its agent gets the
per-agent check below. So does every agent when the listing fails, because a failed
listing is not an empty one. Nothing is remembered between passes: a guest that
someone starts by hand is stopped by the next pass. A full guest Docker lane skips
the stops until the next pass, but orphan cleanup still runs, with a listing of its
own. Immediate stops (company lifecycle, admin provisioning) skip the listing.

For each agent that is left, the worker acquires
the per-agent lock, discards cached row state and freshly reads a still-`stopped`
record before stopping its guest. A missing reference is cleared with a database
compare-and-set on agent ID, expected container ID and `stopped` status, so a
stale retry cannot clear a newer runtime. This retries stop intent, not starts.

[Orphan cleanup](../app/services/agent_orphans.py) requires an owner UUID label,
deployment-network membership and an age of at least two minutes. Missing-agent
orphans are eligible for removal. For an existing agent's duplicate, cleanup
additionally honors the active-upgrade guard and verifies that the recorded owned
guest is a distinct container before removing the duplicate by inspected ID. A
blank or matching recorded reference is not enough to justify duplicate removal.
Do not replace these checks with broad name-prefix pruning.

The sweep reads its listing with one `docker container list` plus one batch
`docker container inspect` per 100 containers. A guest that disappears between the
two is left out and is not a candidate. A malformed or mismatched batch answer makes
the sweep log a warning and skip that pass. Before anything is removed, each
candidate is locked per agent, its agent row is freshly read and the candidate is
re-inspected, whether or not its agent still exists: the ownership label, the
deployment network and the age must still hold, and the inspected ID must equal
the listed one. When the agent exists, its
recorded container is inspected too and must carry the same ownership label;
nothing is removed if it is the same container as the candidate. A candidate that
passes is stopped and removed by its container ID.

`GET /api/agents/{agent_id}/metrics`, subject to normal agent access checks, adds
safe [container observations](../app/services/guest_container_status.py):
ownership label/match, observed and expected names, restart count, optional Docker
health status/failing streak, OOM-killed state, memory/swap/CPU/PID limits and
persisted-versus-published gateway-port drift. Limits retain Docker units and
unlimited sentinels; unavailable observations can be null. A legacy owned name
can differ from the canonical expected name without losing ownership.

`expected_limits` is the [target](#guest-limits) the next start or resume would apply
(`memory_bytes`, `memory_swap_bytes`, `nano_cpus`, `pids_limit`, and `cpu_shares`, null
without a tier). `limits_drift` is true when the inspected hard limits differ from it:
swap must equal memory, and without a tier's CPU shares only Docker's default weight
matches. `limits_drift` is null without an observed HostConfig. A drifted stopped guest is corrected when it
resumes; a drifted running guest stays as it is until then.

These fields supplement existing container status. Missing/error observations
are reported safely without raw environment, logs or exception dumps. Health,
OOM history, ownership and port drift are diagnostic evidence, not application
readiness, automatic repair or a reason to assume a retry will succeed.

## User-Stop Notification

After a user-requested `POST /api/agents/{agent_id}/stop` whose Docker stop is
confirmed and whose `stopped` runtime is committed, the engine publishes one
`AgentStopped` event on the Redis Pub/Sub channel `agent_lifecycle` through
[the shared event helper](../app/core/events.py). It is published from
[the stop lifecycle](../app/services/agent_lifecycle.py) while the per-agent lock
is still held, with this
[typed payload](../app/services/agent_lifecycle_events.py):

```json
{"version": 1, "event": "AgentStopped", "agent_id": "<uuid>",
 "container_id": "<current id or null>", "stopped_at": "<UTC ISO-8601>"}
```

`container_id` is the committed reference: retained after a normal stop, `null`
when Docker confirmed the guest missing. Docker-confirmed missing or already
stopped guests count as stopped. A failed stop (502, ownership refusal, upgrade
gate), a persistence or commit failure, and the no-Docker compatibility
mode publish nothing.

Limitations: Pub/Sub is at most once with no replay, so a subscriber that is
offline or a Redis outage loses the event; publish errors are logged as a warning
and never change the HTTP response. Each successful request publishes, so
repeating Stop produces duplicate events and consumers must tolerate them. A
failed stop already committed `stopped`, so a later successful retry still
publishes. Heartbeat retries, disables, crashes and the stopped-container worker
are not producers of this event.

## Lost Guest Recovery

A guest container can disappear outside the engine (manual `docker rm`, a Docker
reset), and an agent pinned to an image id loses its image when that local image
is rebuilt. An owned container can also stop outside the engine while the agent
is still recorded as running. The engine records these losses and alerts platform
admins; the agent manager chooses the recovery action. Detection never starts,
stops, updates or removes a guest.

**Detection** ([recording](../app/services/agent_runtime_loss.py)):

- `image_unavailable`: a start (HTTP or the start reconciler) fails because the
  image is a local reference or `sha256:` id that is absent from the daemon
  ([`GuestImageUnavailableError`](../app/services/guest_image.py)). Its failure
  code stays `runtime_failed`, so the reconciler keeps retrying as before. Pull
  failures, deadlines and Docker errors are not losses.
- `container_missing`: native dispatch finds no owned guest at all while the
  agent is recorded `running`, no start operation is pending and no OpenClaw
  update run is active.
- `container_stopped`: native dispatch inspects an owned guest in Docker state
  `exited` or `created`, with `restarting` not true, under the same recorded-running,
  pending-start and active-upgrade guards as a missing guest. Use ordinary Start
  to resume it. Running, restarting, dead, other states, inspection errors and
  failed guard lookups do not record a stopped loss. Ownership resolution still
  requires the exact agent label. Both dispatch losses preserve `guest_unavailable`
  and release the exact delivery claim back to `pending`; reporting is best effort.

One `agent_runtime_losses` row per agent keeps the detection and notification time
for repeated reports of the same reason. A different reason replaces reason and
image, resets detection time and clears the notification claim so admins are
alerted again. Recording and alerting
are best effort and never change the start or dispatch result. The table is a new
baseline `CREATE TABLE IF NOT EXISTS` with no foreign key; agent and company
deletion remove its rows. No existing table is altered and no upgrade patch is
involved.

**Visibility:** `GET /api/agents/{id}/lifecycle` returns `runtime.loss`
(`{"reason": "container_missing" | "image_unavailable" | "container_stopped", "detected_at": "<UTC>"}`
or `null`) from the database without Docker. `GET /api/agents/{id}` returns the
same object as `runtime_loss` so chat members see it; list endpoints leave it `null`.

**Notification:** the first report of a loss claims `notified_at` with a
conditional update, so exactly one process sends one `system_alert` to every active
platform admin. Rows carry `ref_id` = agent id, `link` = `/companies/{tenant_id}`
(or none) and sender `System`, and never `agent_id`: heartbeat drains unread rows by
`agent_id` into the agent prompt. The plain-text body lists agent, company, reason,
recorded container, unavailable, pinned and configured images, detection time,
pending message count and the recovery action. Stopped-container alerts explain
that the guest still exists and ordinary Start resumes it. A changed reason, or
a loss cleared by a published start and later detected again, alerts again.

**Recovery endpoint:** `POST /api/agents/{agent_id}/start-new-container`
([service](../app/services/agent_container_recovery.py)) has the same
authorization as `/start` (`manage`, else 403; incomplete setup 409) and runs in
the same exclusive per-agent section, so the start reconciler defers. It refuses
with 409 `guest_container_present` while an owned guest exists that is not what a recovery that failed
forward leaves behind (below; otherwise use Start) and
409 `guest_image_unavailable` when neither a usable pin nor the configured image
is present. An inspection or ownership failure is 502 `guest_start_failed`; the other refusals are 409
`guest_setup_incomplete`, `guest_start_ineligible` and `openclaw_update_in_progress`, and all of them
answer before anything is begun.
Otherwise it begins, or joins, the start operation like `/start` and answers **202** with the
`AgentOut` as it was before the start. A tracked background task that holds the per-agent lock the whole
time runs the rest (snapshot and pin clear when the pin is stale, then the start). Its failures are
recorded on the operation (`lifecycle.start.last_failure_code`), never answered; see the
[failure table](#ports-and-durable-failures). A guest that is present with no pin and a complete
recovery snapshot, which an earlier recovery that failed forward leaves behind, makes the click a plain
start (no snapshot, no pin change, never a rollback); any other present guest is still 409
`guest_container_present`. Pressed while the task holds the lock, it answers 202 for a scheduled pending
start (no second execution) and 409 `agent_workspace_busy` otherwise. Without Docker it follows
`/start`'s `idle` path.

**What carries over:** everything durable lives in the host agent directory
mounted at `/home/node/custom-state`: OpenClaw transcripts (the session key comes
from the Postgres reply binding), `openclaw.json` MCP servers, `state/openclaw.sqlite`
(cron jobs, MCP OAuth, skill uploads, plugin state), `skills/`, `plugin-skills/`
and gogcli credentials. The new container is created with the usual rehydration,
so history, MCP, skills and cron jobs survive; only container-layer caches are
lost. No history is injected. A lab check from OpenClaw 2026.11.13 to 2026.12.1 kept
every automation the agent had created (every-job and one-shot) firing after the swap
with no doctor or edit step; the state databases migrated in place at the first start. A run that was
executing when the old gateway died is recorded as an error ("job interrupted by
gateway restart") and not retried.

**Snapshot:** when the agent is pinned to a vanished image and the configured
image differs, the new guest may migrate state one way. Its task first commits
a copy of the agent directory under `_upgrade_snapshots/<id>` (a fixed id per agent,
distinct from upgrade run ids), clears the pin with a compare-and-set and starts on
the configured image. A published start drops the snapshot (`guest_published`; the recovery adds
no second cleanup), and so does the cleanup after a company transfer, because the old company's keys
are in it. The recovery is forward-only: a recorded failure, a yield to shutdown or a
cancellation leaves the guest, the pin and the snapshot as they are at that moment, and the operation
retries from there. Only a Stop (or the agent ceasing to qualify) that the task sees after it cleared the
pin rolls back: it removes the writer, restores the snapshot, re-pins the old image (committed) only if
the pin is still empty, then drops the discarded state, in that order, and it stops at the first step that
fails (the snapshot is kept and the pin stays empty, since restoring under a live guest would split its
state). A Stop seen before the pin clear drops the attempt's own snapshot and leaves the pin. Limits: the
original pin lives only in the task, so a process that dies between the pin clear and the publication
cannot put it back, and a later Stop is not a guaranteed rollback. A host disk short of its
[headroom](agent-state-snapshots.md#host-disk-headroom) fails the snapshot before anything
is written: after the 202 that is recorded as `configuration_failed`, the operation parks and the pin
stays. A guest I/O lane with no room for a snapshot step, or one a shutdown closed, is not a failed copy: the step is
turned away before it starts and recorded as the retried `runtime_failed`, with the pin and the state as they were.

**Running observation:** native dispatch clears only a `container_stopped` loss
when the owned guest is observed running. The delete checks the reason in the
same statement, preserving a concurrent missing-container or unavailable-image
report. A failed clear never changes the dispatch result.

**After publication:** every published start clears any loss reason, drops a leftover
recovery snapshot, forgets this process's release backoff for the agent and wakes
all its pending lanes, so messages queued during the loss are answered at once.
Other processes keep their own backoff (up to 30 s) and catch up through the
one-second dispatch reconciler, about 31 s in the worst case. OpenClaw cron runs
that fell due while the guest was gone are not replayed by the engine; the jobs
themselves persist, and any catch-up is up to OpenClaw's own scheduler.

**Measured recovery:** with the engine as a host process and a 1.25 GiB agent directory (80,000 files), the
snapshot copy takes 18.5 s inside the task (9.5 s as a bare directory copy), the start that follows takes 24 s
to publication, and a click publishes a running guest on the configured image about 42 s later.
`POST .../start-new-container` answers 202 in 0.05 to 0.15 s throughout: its task holds the per-agent lock,
passes the refusals and begins or joins the start operation, and the request waits for nothing after that.
`GET .../lifecycle` shows `start.state` `pending` from the first poll after the answer until the publish, then
`succeeded`; at that point the pin is NULL, the loss is cleared and the snapshot is dropped. A Stop pressed
during the copy answers 409 `agent_workspace_busy` after its 1 s lock wait with the operation already
cancelled; the task ends at its next checkpoint after the copy, drops its own snapshot, leaves the original pin
and starts nothing.

**Crash points:** a process killed at one of the points below leaves the state shown. Every row keeps the rule
that whenever the pin is NULL and the recovery is unpublished, the pre-recovery state is in the committed
snapshot or in the agent directory.

| The process dies | Pin | Snapshot | Agent directory | Operation | What happens next |
|---|---|---|---|---|---|
| Before the operation is begun | original (stale) | none | untouched | none | A click starts afresh |
| After begin, before the snapshot | original | none | untouched | pending, due, 0 attempts | The reconciler's plain start fails with `runtime_failed` against the stale pin and keeps failing; a click joins the same operation and takes the unpin path |
| During the copy | original | only the `.tmp` staging | untouched | pending | A click removes the staging, takes a fresh snapshot and recovers |
| After the snapshot, before the pin clear | original | complete | untouched | pending | A click drops that snapshot, takes a fresh one and recovers; the reconciler's plain start fails as in the second row |
| After the pin clear, before or while the guest is created | NULL | complete | the pre-recovery state (the candidate writes to it once it runs) | pending, 0 attempts (1 once the guest is created) | The next process's reconciler starts on the configured image, publishes, clears the loss and drops the snapshot |
| Rollback killed after the writer removal | NULL | complete | the candidate's state | cancelled | A plain Start publishes forward on the configured image and the publish drops the snapshot |
| Rollback killed after the restore, before the re-pin | NULL | none | the restored pre-recovery state | cancelled | A plain Start uses the configured image; the publish removes the `<agent>.rollback-<run8>` directory that holds the candidate's state |
| Rollback killed after the re-pin, before the final drop | original | none | the restored pre-recovery state | cancelled | The next recovery's leftover drop removes the discard directory |
| After the publish, before its cleanup | NULL | complete | the running state | succeeded | The loss record and the snapshot stay while the agent runs; a click takes the plain-retry path (202, no snapshot, no pin change) and removes both |

A yield (SIGTERM) before the pin clear leaves the same state as a kill at that point, with the operation never
reserved, so a first yield costs no attempt. A rollback that finds no committed snapshot to restore re-pins
nothing and drops nothing: the pin stays NULL, the agent directory keeps the candidate's state and the
operation is cancelled, so the next Start goes forward on the configured image. Until a click joins the
operation again, the lifecycle shows a pending start whose last failure is `runtime_failed` whenever the
reconciler has tried it against the stale pin.
