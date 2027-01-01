# Shared OpenClaw runtime

One guest serves each agent. Its workspace, memory files, skills, gogcli
credentials and MCP servers are shared per agent. Conversations are not: each
user has one private conversation per agent, and no shared conversation exists.

## Human lanes

A user's conversation with an agent is a canonical `chat_sessions` row:
`source_channel = 'web'`, `is_primary` and not `is_group`
(`shared_chat.is_canonical`). `uq_chat_sessions_primary_platform` allows one per
`(agent_id, user_id)`. The user's web turns, linked IM direct messages and
Personal WhatsApp bursts all land in it. Group, agent-peer and trigger
conversations retain their own IDs and use ordinary lanes.

`shared_chat.ensure_canonical_session` creates the row through
`chat_session_dao.insert_primary_platform`, an insert with `ON CONFLICT` on that
index followed by a read. `openclaw_human_lane.human_lane_session` classifies a
conversation ID with one unlocked read. The lane lock re-checks the predicate,
which stays valid because nothing updates `is_primary` after insert.

Each canonical row is one FIFO lane per `(agent, user)`. Lanes of different
users run in parallel (see `OPENCLAW_AGENT_MAX_PARALLEL_TURNS` below).

## Queue and destination contracts

Both enqueue helpers accept optional keyword `reply_session_id: UUID | None`.
For a human IM turn, `conversation_id` is the sender's canonical session UUID
and `reply_session_id` identifies the existing provider session. In one
transaction, enqueue locks and validates the provider session and inserts the
pending gateway message plus its existing `gateway_report_deliveries` IM intent.
Web turns omit the destination. Enqueue refuses a canonical-session turn whose
sender is not the session owner. Equal-content human-lane turns are distinct;
transport receipt/event deduplication remains the caller's responsibility.

The accepted destination is immutable. Session deletion must hold the provider
session lock and reject while `gateway_report_delivery_dao.has_outstanding_session`
is true. That predicate includes pending execution and active delivery attempts,
but excludes acknowledged and terminal intents. Session channel/external identity
must not be repurposed while those intents are outstanding.

Native dispatch uses `openclaw_shared_dispatch.claim_ready_shared` as the sole
human-lane claim authority; its request names the lane's session. It locks the
current tenant/owner/agent scope before that canonical `chat_sessions` row,
refuses while any turn of the lane is delivered, and claims the lane's actual
earliest ready pending `(created_at, id)` item. An unready
Personal WhatsApp burst head blocks younger rows. A stored provider/model selection
that an assigned model still matches runs as stored. One that no assigned model
matches any more (the company switched or retired the model after the turn was
queued) is routed like a fresh turn at claim and the new selection is stored on the
row; a lane stays blocked only while the company has no usable model. Claims commit
before guest inference, with no database transaction held across RPC.

`openclaw_routing` re-lists pending work after commit and schedules one
`TaskAdmission`-owned task per `(agent_id, conversation_id or message_id)` lane;
enqueue returns without waiting for inference. Lanes of one agent, including the
human lanes of different users, run in parallel up to
`OPENCLAW_AGENT_MAX_PARALLEL_TURNS` (default 4, range 1-16). Setting it to 1
serializes them to one turn at a time per agent. A wake during a lane task
coalesces into one more pass through that lane. Each human lane remains FIFO.
All scan and lane tasks are registered for shutdown drain; queued tasks recheck
admission after acquiring their agent's semaphore. This limit is per engine
process;
database claim guards enforce one delivered turn per lane across processes.
Real parallelism is also bounded by OpenClaw's `agents.defaults.maxConcurrent`
(default `max(8, CPUs x 4)`) and by the agent's tier CPU allowance (the tier table in
[guest-containers.md](guest-containers.md#guest-limits)).
Guest resource limits apply when a guest is created or replaced and when a stopped guest
resumes; a running guest is never updated.
The required worker loop
`openclaw_dispatch_reconciler` wakes pending lane heads in keyset pages of 50, with a
one-second scan interval. A page walks the partial `ix_gateway_messages_pending_order`
index from its cursor and reads at most 20 pending rows per head it can return (1,000), so
a tick costs the same however much is queued behind the last head: such a page can hold no
head and still moves its cursor past the rows it read. The delivered page walks the partial
`ix_gateway_messages_delivered_order` index from its cursor, whatever the number of reply
bindings. On a large existing `gateway_messages`, build those two indexes,
`ix_gateway_messages_agent_created` (the newest-first agent listing), `ix_gateway_messages_lane`
(the newest message of a lane) and `ix_gateway_messages_completed_at` (the retention reclaim, see
[`gateway-report-delivery.md`](gateway-report-delivery.md)) with `CREATE INDEX CONCURRENTLY IF NOT EXISTS` and the
baseline definitions before rerunning bootstrap: the baseline's plain `CREATE INDEX`
blocks writes to the table until the bootstrap transaction commits. A concurrent build that fails leaves an invalid index
under the same name. Drop it and build it again, because bootstrap skips any name that exists.
A second, independent delivered-page cursor completes a
delivered turn with an interruption notice (through `settle_native_report`, so the
next queue head wakes) only on exact guest evidence, read by
`openclaw_interrupted_inputs` for the session key of the claim's reply binding, which
must still be current at settlement, that a guest restart ended the turn for good.
A turn queued behind another run, whose one `session_pending_inputs` row for the run
and `<message UUID>:user` key reads `cancelled` with end cause
`restart-unrecoverable` and no consumed event (agent schema 43), never started and
gets the "interrupted before it could start" notice. A run the restarted gateway did
not resume, whose session entry reads `killed` with `abortedLastRun` and
`lastRunId` equal to the message UUID, no in-flight `lifecycleRunId` and no resume
marker, and whose transcript holds its input once and no completed reply of that run
after it, may have done part of the work (tools included) and gets the "interrupted
while working on this request" notice. A resumed run is read by
`openclaw_recovered_inputs`: the entry reads `done` with a new `lastRunId` and no
marker, that run's single clean assistant `stop`/`end_turn` reply answers, through
its `parentId` chain, the restart-resume input whose `provenance` is
`{kind: internal_system, sourceTool: restart, runId: <message UUID>}`, and every later
event reads. Entry and events come from one contained, read-only live-WAL SQLite
snapshot bounded in time, entry size and the newest 1000 events of the session's
current window; event lookup ignores the advanced reply cursor and never rewinds it.
The events are read only when the entry already meets every entry condition of the
killed run or of the resumed run above; a cancelled queued turn is settled from its
`session_pending_inputs` row without them.
Each delivered page opens one snapshot per agent for both kinds of evidence. A
transcript or settlement failure is logged with that turn's IDs; the scan still
checks later turns and advances the delivered cursor. A database error withholds
the progress beat without blocking later rows. The next page or lap reads fresh
evidence, and checks for a published reply are never cached.
`openclaw_recovered_dispatch` then reauthorizes tenant/users, agent, session and
binding in that lock order and adopts only the exact `(binding, event)` receipt's
existing deterministic assistant, matching agent, user and conversation, with no
pending media text or publication. Completion fences the captured `delivered_at`,
binding, message, agent and `delivered` status. It reuses report finalization and
the existing assistant content/attachments without inserting another chat message.
The completion notification closes the original turn using that existing assistant ID.
The independent delayed-reply worker never settles native input;
incomplete receipts wait for that worker and a later dispatch scan.
Delivered input is never released or resubmitted, whatever the evidence;
absent, ambiguous, malformed, unreadable or pre-restart evidence leaves it `delivered`. The one rerun is the live
wake's own, inside the claim it still holds, of a turn the gateway refused unseen because its model was not yet in
the guest's allowlist ("A turn refused by the model allowlist" below); it is not a release. Ordinary conversations use
`openclaw_native_claims.claim_ordinary_turn` under shared tenant/owner locks plus
the exclusive agent lock and retain their own FIFO lanes; a delivered predecessor
blocks its lane. Sharing tenant and owner lets claims and settlements of sibling
agents proceed concurrently, while every ACL mutation (`FOR UPDATE` on the same
rows) still waits for them, and a claim that starts after a mutation committed
refuses on its fresh eligibility check. A transaction holding these share locks
must never take `FOR UPDATE` on the same tenant or user row.
Ordinary claim/settlement uses `FOR SHARE` on tenants and `FOR KEY SHARE` on
users. The latter permits quota updates while still excluding ACL mutators'
explicit `FOR UPDATE`; a stronger user lock deadlocks with concurrent receipt
insertion holding an agent foreign-key lock.
Both ordinary and human-lane claims check the work gate inside their claim
transaction before claiming the head. A mandatory upgrade notice leaves the
message pending and unclaimed. Gate reads never upgrade tenant or owner locks.

`settle_native_report` takes the same shared tenant/owner and exclusive agent locks
before `record_report` takes the human-lane session lock, then rechecks the captured
owner/tenant. The first winning
completion atomically persists the result, canonical assistant and reply intents.
Publication follows commit, and the next human-lane wake is deferred until commit.
Notifications go only to the sender, who owns the lane.

Only a proven pre-submission refusal or request rejection releases the exact claim
using its `delivered_at` compare-and-set. An accepted or uncertain request, a lost
connection after submission, cancellation after the guest call was handed over or an
unknown transport failure retains `delivered` in every lane. There is no delivered-age
retry, upgrade replay or
automatic reconnect/replay. A failed engine-side preparation read (turn input: stream origin and media refs,
response guard, fresh agent, identity context) happens before any payload is staged,
so it is `not_submitted`/`prepare_failed` and hands the claim back within its retry budget (below). A Docker
observation timeout, output-limit breach or cancellation during execution is
`uncertain` (`exec_timeout`, `output_limit`, `exec_cancelled`) and retains it.
A released lane is paced by the process-local `openclaw_release_backoff`: each
consecutive release doubles its wait from 1 to at most 30 seconds, during which
scans and wakes skip that lane (other lanes are unaffected and the scan interval is
unchanged). A claim refused before any RPC also paces its requested lane on
`lock_timeout`, `config_unwritable`, `model_unavailable`, `agent_unavailable` or
`reconnecting`; the input stays pending. The refusals a claim raises pace the lane
the same way: an active or required upgrade, a pending company-transfer cleanup, an
expired agent and an agent that may not take new work. The end of an upgrade run, a
completed transfer cleanup, a renewed expiry (`PATCH /api/agents/{id}`), the
reactivation of the agent's owner, an ownership transfer and every published guest
forget the agent's pacing in their own process and wake its lanes. A published guest
covers a restart after a billing stop, and a reactivated company or ordinary member
too: their agents were stopped with them and need a start. An empty, active,
not-yet-due, lost, missing-lane or cancelled claim leaves pacing untouched. Any
terminal or uncertain outcome clears it; a restart or another instance starts again
at one second.
An uncertain head blocks its lane until a conclusive completion or one of the exact
restart shapes above settles it; an engine-side `agent.wait` does not (see the `bootId` paragraph below). Any operator recovery must first establish that no old guest
execution remains; a detached Gateway run is not proven cancelled by stopping the
local Docker CLI. This is not an exactly-once execution guarantee.

A turn whose own input cannot be staged is not a guest that cannot take any turn. The staging refusals
(`prepare_failed`, `filesystem_error`, `media_unavailable`; any other failure raised before the guest call is handed
over becomes `prepare_failed`) spend one of the message's pre-dispatch attempts
(`NotAdmittedOutcome.spends_attempt`). The line is `DispatchMark.handed_over`, set when the exec task is created.
`defer_delivery` puts the row back to `pending` under the same `delivered_at` compare-and-set as a release, with
`dispatch_attempts` one higher and `next_attempt_at` 5, 15, 45 or 135 seconds ahead on the database clock
(`openclaw_dispatch_retry.DISPATCH_RETRY_DELAYS`). Both columns live on `gateway_messages`, so a restart or a second
worker honours the same wait and the same budget. Until it is due, `claim_head`, `claim_ordinary_head`,
`lane_head`, `lane_heads_page` and `pending_dispatch_page` leave the row alone, yet it still stands in front of the
younger turns of its conversation (they are no heads), while the agent's other conversations run on. A waiting row
uses none of a scan page's budget, so a page of them never hides a due lane. The fifth failure is final: the claim
stays `delivered` and `settle_native_report(..., claim=claimed)` completes the row once with
`NOT_STARTED_NOTICE` through the normal report path (assistant message, delivery intents, next lane wake), still
fenced on the claim's `delivered_at`, and the lane's next turn runs. Nothing is enqueued or charged again. A
refusal about the guest or the platform (`guest_unavailable`, `bootstrap_pending`, `agent_changed`, an adapter
code, a busy guest, an upgrade or transfer-cleanup hold, an unwritable guest configuration) spends no attempt and
keeps the release and pacing above, but only while the call is still before the hand-over: a hold raised after
`DispatchMark.handed_over` leaves the claim `delivered`. Every settlement the claimant makes, a terminal result as
much as the final failure, goes through `settle_native_report(..., claim=claimed)`, so the late result of an attempt
that a newer claim has overtaken completes nothing and stores no reply. Cancellation before the call was handed over
(`DispatchMark.cut_short`) releases the claim without spending one, and so does cancellation during the wait before
a model-allowlist rerun: the gateway's own refusal proved it started nothing, so `refused_unseen` clears the mark
until the rerun hands it over again. After the hand-over nothing is released, deferred or repeated, whatever the
cause, and the checks above remain the only recovery.

Restart evidence comes from lab dumps of OpenClaw 2026.11.13 and 2026.12.1 guests
(2026-12-03); no tested image writes the old `restartRecovery*` tombstone keys. Photon
sets a fresh `OPENCLAW_GATEWAY_RESTART_RESUME_SCOPE` per container start, so after an
engine-caused stop, crash, replacement or image swap the restarted gateway skips the
old run (`scope-changed`) and leaves the killed shape. An in-process gateway restart,
or an image without the per-start scope, resumes the run under a new run id; the
2026.11.13 resume input names no source run, so those turns stay `delivered`. Until
the restarted gateway finishes that startup step the entry still shows the
pre-restart state, a `resumeAfterRestart` marker after a graceful stop or an
in-flight `lifecycleRunId` after a kill, which neither rule accepts.

## Lock order

Claim (`openclaw_shared_dispatch.claim_shared_turn`): the guest-write flock, then
one short transaction that takes the shared tenant, owner and agent locks
(`openclaw_shared_scope.authorize_lane`), checks the work gate, and calls
`gateway_message_dao.lock_human_lane`. The owner lock is `FOR KEY SHARE`, so an
intake that holds the session lock can still charge the owner's quota. That is `personal_burst_sql.lock_parent`:
`SELECT id FROM chat_sessions WHERE id AND agent_id AND source_channel = 'web'
AND is_primary IS TRUE AND is_group IS FALSE FOR UPDATE`. An ID that fails the
predicate is never locked and the claim blocks with `lane_missing`. Only then
does the claim read the lane's head and mark it delivered.

Settlement (`record_report`, `adopt_recovered_report`) classifies the conversation
with `human_lane_session`, takes `lock_human_lane`, and requires the re-read
candidate to be `delivered` before it completes the turn. For a canonical session,
enqueue takes the same lock (`personal_burst_dao.next_created_at`) before it
assigns `created_at`.

Call `shared_chat.ensure_canonical_session` before locking any chat session row of
the agent, and never while holding `FOR UPDATE` on the tenant, user or agent row:
its insert takes foreign-key locks on them and can deadlock. Personal WhatsApp
events ensure the creator's canonical session in
`channels/submissions._ensure_owner_transcript` before the acceptance transaction,
because `personal_owner` holds `FOR UPDATE` on tenant, creator and agent until
commit. Linked IM senders ensure inside that transaction, in
`binding.bind_channel_conversation`, before the transcript is locked.

## Guest session identity

`openclaw_turns.runtime_session_key` returns
`agent:main:hook:maraclaw:<reply_binding_id>` for newly claimed turns of a `web`
session, which includes every canonical session. The claim transaction creates or
reuses this durable owner/tenant/session epoch before opening the native socket.
Other conversations retain their conversation ID (message ID only when no
conversation exists). A user's web and IM turns select the same epoch key until
its authorization scope changes or history is cleared.

The generated guest config sets `tools.sessions.visibility` to `"self"`, so session
tools see only the caller's own conversation. Memory is OpenClaw's bundled Knowledge
plugin, which the guest image selects in `plugins.slots.memory` at every gateway start;
the engine writes no `memory` keys and no slot or Knowledge keys under `plugins` (its one `plugins` entry pins
Skill Workshop off, see `guest-containers.md`), and drops the retired embedding-backed
`memory.search` and `agents.defaults.memorySearch` from existing configs. Knowledge grants
memory only to a session with a durable chat type: every MaraClaw session is a direct,
owner-private session, so all users of one agent share that agent's single Knowledge vault.
A fact one user's turn saves is visible to every other user of the same agent. To keep it clear
whose fact it is, `build_identity_context` adds the line `- Knowledge attribution for this customer:
<name> (user <first 8 characters of the ID>)` to every turn with a bound sender, and the guest image's
`knowledge-guard` saves the customer's words under that name whatever the model wrote. The guard matches the
wording exactly, so change both sides together. Task goals carry no identity context and keep the model's name, and
a correction made with `knowledge_correct` from the user's own words is always attributed to `User` by Knowledge itself.
Retrieval is keyword search (SQLite FTS5); no embedding service is involved. Native `web_search` and
`web_fetch` are denied and disabled: agents use the Tavily skills, which call the engine's
Tavily proxy, and pass the pages they fetched to `deep_research` as documents.

The generated config sets `tools.codeMode` to `{"enabled": true, "executor": "quickjs"}` for tool-capable embedded
runs ([policy](guest-containers.md#ports-and-durable-failures)). The model sends JavaScript to `exec`, uses `wait` for
suspended runs, and calls `knowledge_remember`, `knowledge_grep`, `knowledge_lookup`, `knowledge_record`,
`knowledge_correct` and `deep_research` as async globals; `catalog.search(...)` handles discovery, MCP tools sit under the `MCP` namespace and
tool denials and visibility still apply. The opt-in [guest memory test](../tests/test_openclaw_native_memory.py) runs a
disposable guest with the generated config and a scripted model. It checks that `exec` takes `code` and `wait` takes
`runId`, and that a second user of the same agent can recall a fact saved through `exec` without seeing the first
user's conversation. Its second case sets `tools.codeMode` to `false` and
finds `knowledge_remember`, `knowledge_grep` and `knowledge_correct` listed by name.

`tools.toolSearch.exclude` keeps those six tools listed by name for runs that use Tool Search, which still defers
other schemas; Code Mode does not use it. Observed on that surface: with every Knowledge tool deferred, a live turn
saved "remember this" to `MEMORY.md`, which Knowledge never reads; with `deep_research` deferred, a live turn had to
build its nested `request` inside `dispatch_action`'s open `args`. All six calls put `budget` inside `sources` (the
first also put `sources` beside `request`); the last three, sent after `tool_describe` returned the full schema, were
`args` strings missing the `}` that closes `sources`. The memory rules of the guest image's `knowledge-guard` and its
`tavily-soul.md` give the matching Tool Search guidance. The config fingerprint prefix is `native-gateway-rpc-v4`; a
different fingerprint rewrites the file.

OpenClaw 2026.12.15 can expose up to eight priority Knowledge tools directly, depending on the
space other plugins use. On the Tool Search surface keep the explicit exclusions above: a tool in the model's list
must be called by name, not through `dispatch_action`.

The guest image's `knowledge-guard` puts its memory rules into the system prompt of every user turn, so they no longer
depend on a soul that points at `skills-soul.md`. It sends a `knowledge_remember` back until the turn has searched
Knowledge, and when a turn that should have saved something did not, it queues a note for the session's next turn. After
an agent's first save it creates OpenClaw's weekly Knowledge review as an automation in the guest: one model run per
agent each Sunday, on the agent's primary model. That run is not an engine turn, so nothing about it, its model use
included, reaches the engine's records. Setting `plugins.entries.knowledge.config.maintenance.enabled` to `false` before
the first save prevents it, together with the nightly relink.

For `knowledge_remember`, quote one continuous passage from the current user message in `excerpt`.
Adding a speaker label that was not in the message causes the save to fail, both in Code Mode and with
direct tools. Put the label in `attribution` instead.

The `hook:maraclaw` segment is an opaque, preserved transcript namespace, not a
requirement to use the retired HTTP hook transport. Native `agent` requests pass
this explicit `sessionKey`, `deliver: false` and the gateway message UUID as
`idempotencyKey` (`<UUID>:2` or `<UUID>:3` when a model allowlist refusal is run again, see below). Gateway session
state supplies conversation continuity.

`openclaw_gateway_rpc.execute_gateway_turn` stages a unique mode-0600 payload and
runs the staged `.maraclaw-rpc.mjs` with Node in the label-proven guest, through
`bootstrap-agent-container.py exec --`. The adapter connects only to
`ws://127.0.0.1:18789`, reads the adjacent `.openclaw-gateway-token`, waits for
`connect.challenge`, and negotiates protocol 4 as a token-authenticated backend
operator with read/write/admin scopes and no device or Origin. It then sends
`sessions.create` with the session key and `<message UUID>:session` as
`idempotencyKey`: a new key becomes a direct session (the chat type Knowledge requires),
and an existing key is adopted unchanged with its history. A key that an earlier bare
`agent` request created never gains a chat type (OpenClaw may also refuse it as "still
active", even when idle); such a conversation keeps working without Knowledge, because any
answer to the session step, a refusal included, is followed by one `agent` request with the
stored provider/model when present. There is no HTTP hook,
model-driven inbox poll/report loop or local CLI fallback.

An `accepted` response is admission only. The adapter validates the matching
message/run ID and terminal `ok`, `error` or `timeout` response on the same request
envelope; a cached terminal can arrive without `accepted`. Bare `ok: true` and
`in_flight` do not prove completion. Ordered terminal text payloads are joined with
newlines. The engine settles success text or safe empty/error/timeout notices;
raw adapter errors are not published. Deadlines are 10 seconds for connection,
20 for the session step, 20 for admission, 840 for the turn plus 30 of grace for the gateway's own
terminal answer, 950 total and 960 for Docker execution. When that wait or the 940-second total timer ends
after the gateway accepted the run, the adapter sends one `sessions.abort` for the run and waits up to 10
seconds for the original agent response: that answer settles the turn with the status it carries (an abort
answers `timeout`, a stalled lane `error`), otherwise the outcome stays uncertain, because closing the socket
does not stop an accepted run. The abort names the run (`key` and `runId`), so a turn queued behind it on the same key still runs, on 2026.12.6 and 2026.12.7 alike (lab, 2026-12-10) and on 2026.12.8 (lab, 2026-12-11: a real-adapter turn in flight on one key, a second adapter turn queued behind it, then a raw `sessions.abort {key, runId}` over a second socket, engine-prepared throwaway state, mock provider, one guest per image; the queued turn ended `ok`); a key-only `sessions.abort`, which the adapter never sends, drops queued turns on 2026.12.6 and keeps them on 2026.12.7 and on 2026.12.8 (same 2026-12-11 staging) unless it carries `clearQueued: true`. Nothing is aborted before acceptance or for an `in_flight` answer. An `in_flight` answer means the key is already running in this gateway process, started by another call: the adapter ends the call at once as uncertain, admission `accepted`, code `in_flight`, sends neither `agent.wait` nor `sessions.abort` and closes its socket, because a second caller never waits on or aborts a run it did not start. Which `agent.wait` answers settle a turn is described under "Resuming a lost socket" below. A terminal `timeout` with empty text is not always a turn deadline: the gateway also answers it when it gives up a run
that was still waiting behind another one (its own queue deadline, a `sessions.abort` or a restart). The gateway answer
below tells the two apart. A session step without an answer is `session_timeout`; like every failure
before the `agent` request is sent, it is `not_admitted`/`not_submitted` and the engine
retries the turn.

The engine asks the adapter for the gateway's own answer with `reportGateway: true` in the request (an optional boolean;
any other type is `invalid_request`). Terminal and uncertain outcomes, never `not_admitted`, then carry a `gateway`
object, parsed into `openclaw_gateway_rpc.GatewayAnswer`: `startSeen` (a lifecycle `start` event for the run arrived),
`bootId` (the gateway's boot id from `hello-ok`, new at every start), `status`, `summary`, `stopReason`, `timeoutPhase`,
`providerStarted`, `reason`, `pendingInputId`, `replaySafe`, `acceptedAt`, `error {code, message}` (a failed `agent`
response), `close {code, reason}` (the first close of the socket) and `reconciled` (the turn was settled through `agent.wait` after a socket loss, see below). Any field may be missing, a malformed one counts as missing
and a malformed object is dropped, so the outcome then settles as it did before. The key is opt-in because an older
engine rejects an outcome with an unknown key: an adapter staged before the key existed ignores it, and an engine that
does not ask gets the old outcome shape, so a deploy that mixes the two is safe. The adapter is rewritten whenever its
bytes differ before every turn (`prepare_native_gateway_files`).

Resuming a lost socket. A closed or failed socket does not stop an accepted run. When the socket
closes or errors after `accepted` and before a terminal answer, the adapter reconnects once and sends
only `connect` and `agent.wait {runId, timeoutMs}`; the `agent` request and `sessions.create` are never
sent again, because a re-sent key can run again after a restart. The turn stays uncertain, with the code
of the loss (`socket_closed` or `socket_error`), when the close code is 1012, when the first `hello-ok`
carried no `bootId` (possible on 2026.11.13), when the new `hello-ok` carries another `bootId`, when the
adapter already sent its own `sessions.abort`, when the loss came before `accepted`, and when the
reconnect fails or closes (there is no second reconnect, and the reconnect has its own 10-second bound).
A late error or close on the replaced socket is ignored. Every `agent.wait` asks for `timeoutMs` = the
smaller of 20,000 and the time left, where the time left runs to the sooner of the terminal wait (840 s
plus 30 s from acceptance) and the 940-second total timer; a bare `{runId, status: "timeout"}` without
`endedAt` only ends that slice, so the adapter waits again. When no time is left, it sends
`sessions.abort` once on the resumed socket and ends uncertain with `terminal_timeout` or `total_timeout`
when the abort answers or after 10 seconds; a later `agent.wait` answer is not read.

Only an answer that carries `endedAt` settles the turn. `status` `ok` with `terminalReply.disposition`
`visible` and non-empty `terminalReply.text` is a terminal `ok` whose text is that reply text (the live
stream text is partial after a drop and is never used); `status` `timeout` with `endedAt` (a provider
timeout, or a queue withdrawal with `timeoutPhase` `queue` and `providerStarted` `false`) is a terminal
`timeout` with empty text. An `ok` answer without a visible reply, a `status` `error` answer, an
`ok: false` answer and an answer for another run leave the turn uncertain with the loss code. The marker
`reconciled: true` sits inside the `gateway` object (the outcome model forbids other top-level keys), next
to `status`, `stopReason`, `timeoutPhase` and `providerStarted` copied from the answer; the answer's string
`error` arrives as `error {message}` without a code. `GatewayAnswer.reconciled` (default false) carries it,
so `never_started` still recognises a withdrawn queued input. The request version and keys are unchanged,
the resume runs for every request, and without `reportGateway` a terminal outcome keeps the plain shape
with no `gateway` object. A malformed marker counts as missing.

Lab (OpenClaw 2026.12.1 guest image, the real adapter and a mock provider, one run each; a node preload
closed the first socket right after `accepted` and the mock held the turn for 12 s): the adapter without
the resume ended uncertain `socket_closed`; the resuming adapter ended terminal `ok` with the mock's text
and `reconciled` true, and its second socket carried `connect` and one `agent.wait` (`timeoutMs` 20000)
only. With an in-process gateway restart between the loss and the reconnect the new `hello-ok` carried
another `bootId`, no `agent.wait` was sent and the turn stayed uncertain. Each run sent exactly one turn
request to the mock; after the restart the stock gateway itself added one resume request ("The Gateway
restarted while you were working ...") that is not an adapter request. Not run live: the deadline path (node
tests only) and an abrupt TCP loss (the preload closes cleanly, code 1005). The `in_flight` answer was run
live on the same image in a second lab: the mock provider held the first turn for 20 s and the second call,
sent 3.4 to 3.9 s into it, carried the same message id. The adapter that waited on an `in_flight` answer
kept the socket and returned terminal `ok` with the mock's text and `reconciled` true after 17.6 s; the
adapter that ends the call at once returned uncertain, admission `accepted`, code `in_flight` in 0.34 s
while the first turn was not aborted and ended terminal `ok`. The mock saw exactly one provider turn request
for the message id in each run.

`openclaw_routing._unanswered_notice` settles a terminal `error` or `timeout` from these fields only, never from the assistant's
text. A terminal `timeout` with `timeoutPhase` `queue` and `providerStarted` `false` (`GatewayAnswer.never_started`)
means the gateway withdrew the input while it waited behind another run, so nothing ran. `stopReason` `timeout`, the
gateway's own queue deadline while the session stayed busy, settles with `QUEUE_TIMEOUT_NOTICE` ("The agent was busy
with other work and could not start this request in time. Please send it again."); any other value or none (`rpc` for a
`sessions.abort`, `restart` for a gateway restart) settles with the reconciler's `INTERRUPTED_NOTICE` ("The agent was
interrupted before it could start this request. Please send it again."). Any other timeout keeps "The agent timed out
before completing this request.", an `error` keeps "The agent could not complete this request." and a turn without a
gateway answer settles as before. The turn is settled, not released: the engine never re-sends it, except the model allowlist refusal below, which runs
again inside the same claim. Uncertain outcomes (a
closed socket the adapter could not resume, a Docker exec failure) stay with their lane head until a conclusive completion or one of the exact
restart shapes above settles them.

A turn refused by the model allowlist. The engine writes a changed model into the guest's `openclaw.json` (the
claim-time write or a company push) and the guest hot-reloads it 1 to 2.6 s later. A turn whose `agent` request
reaches the gateway inside that window is refused: a terminal `error` with `startSeen` false, no `providerStarted`
and the gateway's own message `Model override "<provider/model>" is not allowed for agent "main" by
agents.defaults.modelPolicy.allow. Add ...` in `gateway.error.message` and `gateway.summary`. Nothing ran, so
`openclaw_gateway_rpc.refused_by_model_policy` recognises exactly this refusal (a terminal `error`, no start seen, no
provider start, and that anchored message in `error.message`, else `summary`; never the assistant's text, and no
`ok`, `timeout`, not-admitted or uncertain outcome) and `_run_inbox_wake` runs the turn again inside the same claim:
three attempts in all, after waits of 2 s and 4 s (`MODEL_POLICY_RETRY_DELAYS`, a cancellable `anyio.sleep`). It is
not a release: the row stays `delivered`, no database write happens and no counter exists outside the loop. The capacity
slot is held across the attempts and released once after the last, every exception path and a cancellation end the
wake as they do for a first attempt, except that a cancellation during a wait, or before the rerun is handed over,
hands the claim back without spending an attempt: the refusal proved nothing started, so no reconciler could ever find
evidence for it, and the next claim runs the turn again through the same loop. Each rerun logs one line with the
message id and the attempt number, never the refusal text. The last attempt settles as any
outcome does: the reply on success, the generic `error` notice when the refusal persists (a guest whose gateway
cannot apply a pending provider or key change, for example).

The gateway replays the cached terminal of an idempotency key it already answered, even after the allowlist was fixed:
on a live 2026.12.3 guest (2026-12-06) the same message UUID returned the cached refusal in about 150 ms with no
`accepted` answer, while the same model under a new key was evaluated afresh and answered. Each attempt therefore has
its own key. `execute_gateway_turn(..., attempt=n)` adds `attempt` to the adapter request only for `n` above 1; the
field is an optional integer from 1 to 3 (anything else is `not_admitted`/`not_submitted` with `invalid_request`),
absent and 1 behave exactly alike. For 2 and 3 the adapter submits the `agent` request with `<message UUID>:<attempt>`
as `idempotencyKey` and correlates that value as the run id (acceptance, lifecycle start, stream events,
`agent.wait`, `sessions.abort`), while every line it prints still carries the plain message UUID as `messageId` and
`runId`, so the engine's reading of the adapter's outcome is unchanged. The guest's own records are not: OpenClaw
records the attempt's run id in the transcript (`__openclaw.runId`), in the session entry (`lastRunId`) and in the
restart-resume provenance (`runId`), and names the engine's input `<run id>:user`. Every engine reader of those records
(`openclaw_transcript`, so `openclaw_reply_dao.is_native_run` and the terminal media lookup too,
`openclaw_recovered_inputs` and `openclaw_interrupted_inputs`) maps `<message UUID>:2` and `<message UUID>:3` back to
the message through `openclaw_run_ids`, the one place that spells the shape. Any other suffix, an upper-case UUID or a
foreign prefix stays a different run. `sessions.create` keeps `<message UUID>:session` for every attempt.

An attempt key is unique per attempt number, not per claim: after a release and a re-claim, attempts 1 and 2 may replay
the gateway's cached refusal (about 150 ms each) before a key the gateway has not seen is used.

`bootId` changes on every gateway start, the in-process restart included, and a restarted gateway no longer knows the
runs of the old one. A key must therefore not be re-sent once `bootId` differs from the one at admission: a queued key
is then rejected (`UNAVAILABLE`, "Pending input ownership ended"), a completed key gets a conflict and an interrupted
running key can run again. The engine does not use `agent.wait` to reconcile uncertain turns (evaluated twice, no
change); the adapter uses it inside one invocation (see above). The only `bootId` an engine could compare is the one
of the admission, which exists only in the outcome line the adapter prints when it exits: `gateway_messages` has no
column that can hold `bootId` or `acceptedAt` without a migration, and a turn that ends without an outcome line
(`exec_timeout`, `exec_failed`, `output_limit`, `exec_cancelled`) has none. After any gateway restart `bootId` differs
and `agent.wait` answers a bare `timeout` for an interrupted or queued run; the one exception, a run that completed
before a graceful restart, answers `ok` without text and so could not publish a reply either. While the gateway stays
up and only the adapter died, the transcript and row reconcilers (`openclaw_guest_reads`,
`openclaw_dispatch_reconciler`, `openclaw_recovered_inputs`) already settle completed and interrupted turns from the
guest's own transcript and rows, as described above, and never resubmit a delivered input, and `agent.wait` for a
running or unknown id blocks for its whole timeout. No class of turns is left that an engine reconcile would settle
and these paths do not.

Once the payload carries a valid message UUID, the adapter never exits without an
outcome line: an invalid request or a missing, unreadable or empty token is
reported before any socket as `not_admitted`/`not_submitted` (`invalid_request`,
`missing_gateway_token`); an unreadable payload or missing message ID still exits
nonzero. A failed socket send is `send_failed` and any other error while handling
a frame is `adapter_error`, both mapped by phase like other failures. The adapter
exits 0 as soon as the outcome line, after every queued delta, is flushed, so an
unfinished WebSocket close handshake cannot hold the Docker execution open.

Web-origin turns use adapter version 2 with `stream: true`. The adapter emits
NDJSON deltas for the matching run at most once per 50 ms, capped at 1 MiB of
delta text, followed by the authoritative terminal outcome. The engine's
`openclaw_gateway_stream.DeltaRelay` bridges Docker stdout to the event loop
through 64 reserved slots; overflow drops live deltas, never the terminal result.
Docker output remains bounded to 4 MiB, and each local socket send of a chunk has a
one-second deadline. Only the send is deadlined: canonical-session authorization
and Redis routing run to completion, because cancelling authorization discards the
positive decision it would cache (valid for 5 seconds per socket and ACL version)
and would starve every later chunk whenever it is merely slower than the deadline.
A timed-out send skips that socket and still routes to remote instances. Ingestion
never waits for delivery: each admitted frame is redacted at once, and one sender
publishes a single chunk at a time. Frames that arrive meanwhile merge into one
pending snapshot, so the next chunk carries the latest complete safe text since the
last publication with its newest `seq` (and `replace` when a snapshot arrived). An
append also carries `base_seq`, the `seq` of the publication it extends (`-1` for the
first of a turn): the chain follows what the relay published, never what routing
delivered, and a replacement carries none. Only the relay derives it, through a
value the guest cannot supply (`Published`, not `GatewayDelta`), and the chat wire
refuses a `base_seq` that has no `turn_id` and `seq`, does not precede its `seq`, or
rides a replacement. A slow but healthy path skips obsolete intermediate updates
instead of queueing them.
The native path drains the in-flight chunk and that one snapshot before settlement
for at most 2 seconds (`DRAIN_SECONDS`); anything left is superseded by the
authoritative `done`.
IM-origin turns, including Personal bursts in the creator's canonical session,
remain final-only.

Every native payload also carries `extraSystemPrompt` (`response_identity.identity_prompt`), which the adapter
forwards unchanged to the Gateway `agent` request: keep the agent's own name and persona, and never disclose the
provider, model or routing behind it. `DeltaRelay` passes every admitted delta through a per-turn `StreamRedactor`
before it can be merged into a pending snapshot. It holds back only a tail that may still become a configured model
id (at most the longest alias plus one character), never emits a raw prefix, restarts on a `replace` snapshot and,
after a sequence gap from a dropped delta, withholds appends, whether or not an alias needs redacting, until the next
snapshot or the authoritative `done`.

The same field tells the model how to return a generated file: a line `MEDIA:/home/node/custom-state/workspace/<path>`
(`openclaw_channel_media.channel_input`). Up to 2026.12.20 OpenClaw explained such lines in every turn. 2026.12.21 does
so only in a turn that has a chat channel, and the adapter's `agent` request names none, so without the engine's own line
the model is not told how to return a file. A side question and a goal go through `chat.send`, which gives the
conversation the `webchat` channel: goal turns, their continuations and the ordinary turns after a side question still
carry OpenClaw's explanation (lab, 2026-12-26). A goal turn gets only that one, because `chat.send` refuses
`extraSystemPrompt` for a goal start.

The adapter sends the user's text as `message`, with the operator scopes of the shared token. For such a caller OpenClaw
would run `/new` and `/reset` (any case, optional trailing text) itself: no model call happens and the model context
of that conversation's own session key is dropped, while the engine's history, `openclaw.json` and the workspace stay.
No `commands.*` setting blocks the reset for a shared-token client, so `neutralizeResetCommand` in `gateway-rpc.mjs`
prefixes one U+200B (zero-width space) when the text, after optional leading whitespace, starts with `/new` or `/reset`
(any case) followed by whitespace or the end of the text. U+200B is not whitespace to the gateway's trim, so the text
stays an ordinary turn and the session keeps its history. Every other text that starts with a slash (`/status`,
`/model` in any form, `/default`, `/help`, `/newsletter`) reaches the model verbatim as ordinary text and changes no
guest configuration. A model with tools can still act on the words: in a real-provider run the text `/new` made the
model call `sessions_create` through `dispatch_action` and open a separate session nobody sees. The guard stops the
gateway command, not the model's reading, so the generated config lists `sessions_create` in `tools.deny`
([policy](guest-containers.md#ports-and-durable-failures)). In a lab guest on 2026.12.1 (mock provider) without
the entry Tool Search lists the tool and `dispatch_action` creates an `agent:main:dashboard:<uuid>` session; with it
the tool is not listed, `tool_describe` and `dispatch_action` answer `Unknown tool id: sessions_create`, no session
is created, and the engine's own turn (the `sessions.create` RPC above) still opens its session. Not shown: a real
model reading `/new` with the deny in place, because the lab used a mock provider. The deny does not govern `exec`
running the `openclaw` CLI. That lab ran through Tool Search and `dispatch_action`; `tools.deny` still applies under
Code Mode.

Re-run on OpenClaw 2026.12.3 (2026-12-05; same lab shape as above: guest image `arm64-openclaw:2026.12.3` next to a
2026.12.1 control, the real adapter and a mock provider, one run each). 59 slash-command strings (`/new`, ` /RESET x`,
`/stop`, `/acp cancel`, `/goal`, `/followup`, `/codex permissions yolo`, `/model`, `/status`, `/help` and `/tools`
among them) reached the provider as plain text on both images and no gateway command ran; the tool list the model was
offered was identical on both (20 tools, `sessions_create` absent with the deny in place). With the guard, `/new` kept
the history (one provider call, the follow-up saw the seed message); an adapter copy without the U+200B guard answered
"New session started." with no provider call and dropped the history, and `/reset text` dropped it and ran the
trailing text as a turn, the same on both images. A turn whose provider held 40 s against a 6 s run timeout ended
terminal `timeout` after 9 to 12 s on both, and the next turn on that session was answered after about 44 s on both. A
hot reload that changed the provider during a busy turn applied in 1.4 to 1.9 s on both, the busy turn finished `ok`
and the next turn used the new provider and model. The reload log, filtered to reload, config, plugin, drain, restart
and defer lines, showed a 677 ms main-thread stall in `plugins.metadata.scan` on 2026.12.3 (the plugin plan is
recomputed on reload) and a second 617 ms stall profile a second later; on 2026.12.1 it showed none. Not re-run on
2026.12.3: the socket-loss resume and `in_flight` labs above; the gateway handlers behind `agent`, `agent.wait` and the
restart resume are byte-identical in the 2026.12.1 and 2026.12.3 packages (hash-normalised chunk comparison).

Re-run on OpenClaw 2026.12.8 (2026-12-11; guest image `arm64-openclaw:2026.12.8` next to a 2026.12.7 control, the real
adapter unmodified, engine-prepared throwaway state, a mock-only provider, one fresh guest per batch of at most ten
strings and per image, both images in parallel on one Docker Desktop daemon on macOS). 312 strings went through three
adapter paths (`agent` without and with streaming, and a goal start through `chat.send`) on both images, 936 turns per
image: the `/pair` family and its sub-commands, every text alias of the static builtin command registry, every command
the gateway's `commands.list` returned (113, among them 3 plugin and 63 skill commands), `/new`, `/reset`, `/status`,
`/help` and the near-misses `/pairs`, `/pairing` and `/unknowncmd`, each also behind U+200B. Every turn ended
`terminal` with the mock's reply text and none was answered by the gateway in place of the provider, so no gateway
command ran from adapter text on either image and the guard above was not changed; `/new` and `/reset` reached the
provider behind U+200B. In all 252 cells (63 skill commands sent without the U+200B prefix, two `agent` paths, two
images) the gateway put the instruction "Use the following explicitly referenced skills for this request. Read each
skill's SKILL.md before acting:", the skill's name and "User request:" in front of the command and still called the
provider; on the goal path the provider received the command unchanged. In 6 cells (` /PAIR` on all three paths, both
images) the gateway trimmed the leading space. Three cells met a connect, admission or session timeout under load on
the first attempt and passed on a second attempt in a fresh guest of the same image. Not staged on 2026.12.8: the
adapter's own deadline abort, the `budget_limited` and `usage_limited` goal statuses and gateway restarts.

Socket `chunk` and `done` correlate through `turn_id` (the gateway message UUID).
`chunk.seq` orders updates, and `replace` replaces the live text. An append's
`base_seq` is the `seq` of the preview it extends, so a tab that missed a frame
(joined mid-turn, reconnected, or lost a send) holds that append and every later one
back until a replacement or the `done` arrives, and only that tab does. Once a turn
is paused, any update at or below the newest `seq` the tab has seen is ignored too, so
a delayed frame cannot undo the gap and a stale replacement cannot restart it, and a
refused first frame binds no turn. Only a replacement with a `seq` newer than any seen and no `base_seq` lifts the pause; a chunk that names no turn is not appended to a paused turn, and a `done` for another turn does not lift it. A chunk without `base_seq` (an older engine) is
followed only while its updates are consecutive from `seq` 0, and an older tab ignores
the field. A refused chunk is no sign the turn is alive: the quiet release, which lets
refreshed history end a live turn whose `done` was lost, keeps counting from the last
accepted chunk. A turn paused before it showed anything has no quiet timer, so a history refresh whose last entry has moved to a new assistant reply retires it, while a refresh that ends on the same entry does not. `done.message_id`
remains the persisted assistant message UUID. The frontend ignores stale sequence
numbers, foreign active-turn chunks and chunks for completed turns; a foreign
`done` updates history without clearing another active stream. Final content and
persisted history replace best-effort partial output. An independent HTTP report
can overtake a delayed cross-process chunk; completed-turn tracking handles that
arrival order in the UI.

`[TurnTiming]` logs engine claim, exec, first delta, RPC return, settlement and
publication milestones from message creation, without text or credentials. Raw
`adapter_hello_ok`, `adapter_accepted` and `adapter_terminal` use the dispatcher's
separate process-start origin, which excludes Docker/helper/Node startup. Never
subtract those from engine marks. Web turns that streamed also report
`chunks_published` (every `publish_chunk` call, failed ones included) and
`slowest_chunk_ms`, the longest single publication; both are absent when none ran.
`scripts/latency_report.py` aggregates only intervals sharing one origin alongside
`[RelayTiming]` delivery attempts.

`GET /api/gateway/poll` and `GET /api/gateway/setup-guide/{agent_id}` are removed.
The independently authenticated `POST /api/gateway/report`, `/heartbeat` and
`/send-message` APIs remain. Native terminal settlement does not require a
model-generated HTTP report.

Their lock modes, in the order tenant, owner, agent:

- `/report` takes the tenant `FOR SHARE`, the owner `FOR KEY SHARE` and the agent
  `FOR UPDATE`, as `settle_native_report` does.
- `/heartbeat` takes the tenant `FOR SHARE` and the agent `FOR UPDATE`, and no
  owner lock.
- `/send-message` takes the tenant and the agent `FOR UPDATE`, and no owner lock.
  Queueing the message can change the company's default model later in the same
  transaction (`ensure_agent_company_models`), which locks the tenant
  `FOR UPDATE`. Starting from a shared lock, two senders could deadlock.

`/report` and `/heartbeat` of different agents therefore run beside each other and
beside the company's chat claims. All three read the agent after the locks, so a
stop, a company disable or a billing block that commits first gets the late call
401.

## Task goals

An agent task (`todo` or `supervision`) runs as an OpenClaw goal inside the agent's guest. The engine runs no model
for it: it claims the task, queues one gateway message that starts the goal, and a supervisor settles the task from
the goal's own status. The code is `task_lease.py` (claim, lease, recovery loop), `task_executor.py` (start),
`task_goal_supervisor.py` (settle, ceilings, stop), `openclaw_turns.py` (conversation id, session key and marker),
`openclaw_gateway_rpc.py` (`execute_gateway_turn`, `pause_task_goal`), `openclaw_transcript.py` (`read_session_goals`)
and the adapter `connectors/openclaw-dispatcher/gateway-rpc.mjs`.

A task can also be started from a chat, and a claim that ends without a person stopping it tells that chat; see
[Chat goals](#chat-goals).

### Start

`task_dao.claim` (through `task_lease.claim_task`) moves the task to `doing` under a new claim token and sets its
lease once, to `TASK_RUN_BUDGET_SECONDS` plus 120 seconds (`TASK_LEASE_GRACE_SECONDS`); nothing renews it. A `todo` is
claimed when it is created, in the transaction that inserts it (`POST /api/agents/{agent_id}/tasks/` and the
`manage_tasks` tool's `create` action). `POST /api/agents/{agent_id}/tasks/{task_id}/trigger` claims a task of either
type. Whoever loses the claim starts nothing.

`execute_task` builds the objective from the task's title, its description and `Supervision target: <name>`, each only
when the task has it, joined by blank lines. Text above 16,000 characters (`OBJECTIVE_MAX_CHARS`) is cut so that it
ends in `[objective truncated]` at exactly 16,000 characters, and one task log row says so. The task then gets the model
the agent's normal turns use, and one gateway message is enqueued, not deduplicated, in the same transaction as its
log row. Its `conversation_id` is `task:<task_uuid>:<claim_token_uuid>` and it has neither a sender user nor a sender
agent. The task stays `doing`. `openclaw_turns.is_task_goal_message` recognises the message by that conversation shape
and the missing senders, which a human chat message or an agent-to-agent message never lacks, and `runtime_session_key`
gives it the guest session `agent:main:hook:maraclaw:task:<task_uuid>:<claim_token_uuid>`, so each attempt has its own
session. After the insert, the same transaction locks the task row `FOR SHARE` (`task_dao.lock_goal_start`) and
commits only while the claim is still `doing` under its token with a live lease and no chat pause has saved it as
`stopping`; otherwise it rolls back and leaves the task to whatever ended the claim. A chat pause locks that row before
it saves `stopping` (`chat_goal_operation_dao.begin_stop`), so its stop finds a start queued first, and a start that
comes later queues nothing. A start that fails (the task or the agent is gone, the company has no model, the update gate refuses, the
enqueue fails) or is cancelled gives the claim back with `task_dao.release`, fenced on the token: the task returns to
`pending` with the reason in its log, and nothing reruns it.

For such a message `execute_gateway_turn` sends the adapter `goal: true`, with no `extraSystemPrompt`, no media
instruction and no streaming. After `hello-ok` the adapter checks that the gateway's `features.capabilities` lists
`session-goal-start-v1`; if not, it ends with the not-admitted code `goal_unsupported`. Otherwise it calls
`sessions.create` with the message's model pinned on the session (a refusal ends the start as `session_rejected`),
starts the goal with `chat.send` carrying the intent `{kind: "session-goal-start", version: 1}`, and waits through
`agent.wait` for the goal's first run only. A refused `chat.send` ends as `goal_busy`, `goal_exists` or `goal_rejected`.
The adapter's deadline ends only its wait for the first run. From OpenClaw 2026.12.12, a stopped, failed or timed-out
turn can leave the goal `active` without queuing another turn. The supervisor still applies the stall and budget
limits below and pauses the goal explicitly with `sessions.goal.update`, not `sessions.abort`.

A not-admitted start goes back to `pending` like any refused turn, so a guest whose gateway lacks the capability (an
old image) fails closed: no goal appears, and after `TASK_GOAL_START_DEADLINE_SECONDS` the supervisor cancels the
queued start and returns the task to `pending` with a log row. At the default that is 120 seconds, plus up to one
30-second pass.

### Settling

The worker loop `task_lease_recovery` runs supervision every 30 seconds and then recovers lapsed leases. Supervision is a
walk over the `doing` tasks under a live lease in `(lease_expires_at, id)` order, taken a slice at a time: a slice reads
the next page of up to 200 after the claim the previous slice ended on (one statement that joins the agent and is served
by the partial index `ix_tasks_live_claims`), and a page shorter than 200 ends the walk, which starts again on the
next slice. A cycle runs slices back to back while the walk goes on, stops starting new work after 20 seconds
(`SUPERVISION_SLICE_SECONDS`) and leaves the rest to the next cycle, so recovery runs after every cycle however slow
the guests are. A slice opens each guest's agent database once, read-only, for all of that guest's claims in one
snapshot (`read_session_goals`: the `$.goal` object of the `session_nodes` entry of each attempt's session key), at most
8 guests at a time on a dedicated thread lane, each read bounded to 10 seconds with the wait for a slot included. A read
that misses its bound is abandoned but keeps its slot until its thread returns, and a guest whose last read has not
returned is not read again: its claims stay unreadable and settle nothing, so a guest that never answers holds one slot,
never the lane. Every snapshot is closed before the slice settles or pauses
anything. The task is settled from the goal's own `status`, never from the start message, whose outcome only describes
the goal's first run:

- `complete`: the task becomes `done`, or `pending` for a `supervision` task. The log row carries the goal's turn and
  token counts and its last status note, and an activity entry is written.
- `paused`, `blocked`, `usage_limited` or `budget_limited`: the task returns to `pending` with a log row that names
  the status, the counts and the note.
- `active`: the goal is held to the ceilings below.
- No goal (no `session_nodes` table, no entry, or an entry without a goal object): the task is left alone until the
  start deadline.
- Goal state that cannot be trusted or read (an oversized, ambiguous or malformed entry, an unknown status, an SQLite
  or OS error, a missing or unopenable database file, a read past its bound): nothing is settled, however old the
  claim, only the claims it concerns are affected, and at most one warning per claim is logged every 10 minutes.

Every settle is fenced on the claim token and a live lease, so a task someone else already moved is not touched. The
goal's note is text the guest wrote: it is cut to 500 characters, stored in the task log and never interpreted or
logged.

### Ceilings

Three settings bound a goal. The supervisor measures all of them; the adapter measures none.

- `TASK_RUN_BUDGET_SECONDS` (default 1800) is the wall-clock ceiling, counted from the claim on the database clock. An
  active goal past it is paused.
- `TASK_GOAL_STALL_SECONDS` (default 900): an active goal whose `updatedAt` (compared as stored), `continuationTurns`
  and `tokensUsed` all stay the same for this long is paused. The clock is the supervisor's memory, kept per claim: a first
  sighting starts it, a new claim of the same task starts a new one, and an engine restart restarts it.
- `TASK_GOAL_START_DEADLINE_SECONDS` (default 120) is how old a claim may be with no goal in the guest. Its start
  message is cancelled while it is still `pending`; a start the guest already took is not cancelled, and one the
  dispatcher claims during the cancel is left for the next pass. The task returns to `pending` with a log row that
  names the likely reasons.

A pause is one adapter exec, `op: goal_pause` (`pause_task_goal`): the adapter describes the session and pauses the
goal, with a note, only when it is `active`. A pause runs on its own threads (`GOAL_PAUSE_LANE`), so it does not wait
for turns. `GoalPauseResult.PAUSED` and `NO_GOAL` return the task to `pending` with a log row. `NOT_ACTIVE` settles
nothing, because the goal may have just completed and the next pass reads its real status. `FAILED` keeps the task
`doing`, warns once per task and cause every 10 minutes, and tries again on the next pass. A pause that keeps failing
leaves the task `doing` until its lease expires; `recover_expired_leases` then returns it to `pending` with a log row
and does not rerun it.

### Cancelling

`stop_task_goal` runs before the write when the `PATCH` route changes a task's status, when the `manage_tasks`
`update_status` action changes it, and before the `delete` action. It does nothing for a task that is not `doing`
under a claim. Otherwise it cancels the claim's start message if that is still `pending`, so no goal can appear. If it
is not, it pauses the goal; while the pause finds no goal but the start message has been delivered to the guest, it
asks again every 2 seconds. A failed lookup of the start message does not skip the pause. The whole stop gets 20
seconds and never blocks or fails the mutation; a pause not yet sent to the guest by then is not sent. When it could not
stop the goal it writes one task log row saying so (a delete writes none, because it deletes the log with the task).
A status write revokes the claim in the statement that
writes it, and a delete removes the row, so the supervisor no longer reads that goal. The pause stops the goal from
continuing, not the agent turn already running, which can still finish its tool and model calls (see Limits under
Chat goals).

### Concurrency

One agent runs at most `OrganizationPlanId.concurrent_task_goals` goals at once: 1 on Pro, 1 on Max and 3 on Ultra, and
1 for a system agent or an agent with no organization (`task_lease.task_goal_limit`). `task_dao.claim` enforces it
atomically: it locks the agent's `agents` row (`FOR NO KEY UPDATE`), and the update that takes the claim counts the
agent's other tasks that are `doing` under an unexpired lease. Nothing queues. A `todo` created on a busy agent stays
`pending` with the `BUSY_AGENT_LOG` row in its log, and has to be triggered again once a goal has finished; the trigger
route answers 409 and names the limit (or says the task already runs).

### Limits

- The agent's identity and system prompt do not reach goal turns: the adapter sends no `extraSystemPrompt` for a goal
  start, and the gateway refuses one.
- Engine-side tools (`manage_tasks`, the `send_*` tools and the rest of `agent_tool_exec/`) are unreachable from a
  goal, which runs in the guest like any native turn; only what the guest itself offers is available.
- The objective is the only conversation context: the session is new for every attempt, so no chat history comes with
  it. The agent's workspace and memory files are shared as for any turn.
- Goal sessions accumulate in the guest, one per attempt (the claim token is in the session key), and nothing in the
  engine removes them.
- The reader opens the guest database read-only, and a read-only connection cannot open a WAL-mode database whose
  `-wal` and `-shm` files are missing (`unable to open database file`), as can be the case for a guest that was stopped.
  That goal cannot be read, so the supervisor settles nothing and the task stays `doing` until its lease expires (about
  32 minutes at the default budget), when `recover_expired_leases` returns it to `pending`.
- Only the start message is an engine turn, and it counts toward `OPENCLAW_AGENT_MAX_PARALLEL_TURNS` while the adapter
  waits for the first run. The continuation turns the goal runs after that happen inside the guest, outside that limit,
  and neither they nor the start message are charged against the agent's daily message cap.
- A first reply with no text settles the start message with "The agent completed the request without a text response."
  (`native_completion_result`), and a first run that errors or times out settles it with the usual notice. Only the
  goal's own status settles the task, so the goal may still complete.

## Chat goals

A member can start, check and pause a task goal from a chat by typing `/goal` (grammar and surfaces:
[channels](channels.md#the-goal-command)). Chat is a front door to the pipeline above, not a second runtime: a start
creates a normal `todo` task owned by the sender, claims it and runs it as a task goal, and the supervisor settles it
like any other. `chat_goal_command.py` parses the command. Both `chat_submissions.accept_submission` and
`channels/submissions.accept_channel_event` record the operation in the same transaction as the message or receipt.
`chat_goal.py` runs it after commit. If that process stops, `chat_goal_worker.py` can take over an unfinished
`chat_goal_operations` row once its hold lapses. The recorded result, dispatch attempt, reply and completion are
separate checkpoints. Reinstalling the baseline does not turn old messages into commands.

### Start

`chat_goal._start` answers an empty objective with a usage reply and one above 16,000 characters
(`OBJECTIVE_MAX_CHARS`) with a reply that names the limit. Otherwise, in one transaction, `task_dao.create_from_origin`
inserts a `todo` task and `task_lease.claim_task` claims it. The task's `created_by` is the sender, its title is the first
non-empty line of the objective cut to 80 characters, and its `description` is the objective. Two columns say where it
came from: `origin_session_id` is the chat session the notices go to (a foreign key to `chat_sessions` with
`ON DELETE SET NULL`), and `origin_key` is the idempotency key behind a unique partial index (`ix_tasks_origin_key`):
`web:<user message id>` for the web, and `im:` plus a SHA-256 of the config id, provider and event key for a provider
chat. Both are NULL for a task created through REST or `manage_tasks`. A second insert with the same key creates nothing
and returns the existing task, so a replayed message never starts a second goal.

A claim the tier refuses (see Concurrency) rolls the whole transaction back: nothing is created, and the reply says the
agent already runs as many goals as its plan allows. REST and the tool leave a `pending` task instead; chat differs on
purpose, because a pending row nobody sees helps no one. `execute_task` is scheduled after the transaction commits, so it
never races its own row. The result and task claim commit together. Dispatch is marked before guest work, so recovery
does not blindly repeat an uncertain start. Recovery dispatches only a claim that may still start on the database clock
(`task_dao.goal_startable`), so a lapsed lease or a pause in progress starts nothing. `run_goal_operation` runs outside any open transaction, because the claim takes an
exclusive lock on the `agents` row, which the accept transactions avoid. A start is not charged a daily message, as
creating a task through REST or the tool is not; the tier's slots and the run budget bound its cost. The goal sees only
the objective.

### Status and pause

`/goal status` reads the database only. It lists the caller's own `doing` tasks on that agent that were started from a
chat (those with an `origin_key`), oldest first: the title cut to 80 characters, how long the goal has run, and the
latest task log line, redacted like any agent reply, with its whitespace collapsed and cut to 200 characters. It never
asks the guest.

`/goal pause` captures the caller's running goals at acceptance, whichever chat they came from. Each
`chat_goal_pause_targets` row identifies one task and the execution it held then. A replacement execution is left
alone. The command replies at once. `chat_goal_pause.py` then runs, for each captured goal, `stop_task_goal` (the stop
under Cancelling) and returns the task to `pending`, fenced on its claim token, with the log row `Paused from chat.`. One
outcome message follows in the chat the command came from, with one line per goal: paused; already ended (the claim had
moved first, so the task keeps what the supervisor settled, even when that settle wrote a log row while the stop ran); or could not stop (the task is `pending` anyway and the goal
may keep running in the guest until it ends). A paused task is run again from the Tasks page as a fresh run; there is no
`/goal resume`. If the worker stopped after recording that a stop was underway but before saving its outcome,
recovery reports that stop as unconfirmed rather than sending it again. A reply that could not be posted stays
eligible for recovery with increasing delays of up to 15 minutes. Retrying the reply does not repeat the guest work.

### Web path

`accept_submission` parses the stored message text, only for a message of a web session (`shared_chat.is_web_session`: `source_channel` `web`, a web group session included, because the ack is answered on the socket) with no attachment and no inline image. A message in a provider or agent session the user may write to (an organization admin can open both from web-e) is a plain turn, as it was before chat goals. A command
is stored and reserved like a turn, but it skips `charge_conversation_quota`, `ensure_workspace_within_quota`,
`charge_agent_daily_message` and the gateway enqueue. A start still runs `prepare_openclaw_message` and discards the
result, so a missing company model or an update window refuses it for the same reasons as a turn; status and pause skip
it. The user's message is stored as typed. After the accept transaction commits, `websocket.py` calls
`chat_goal_web.answer_goal_command`, which runs the command and posts the reply: one assistant `chat_messages` row under
an id derived from the key, and one `done` frame to the sender's sockets of the session whose `message_id`, `entry_id` and
`turn_id` all equal that id, so it never clears a reply that is streaming. No `status` `thinking` frame is sent, because
no turn runs.

A resent `client_submission_id` is a replay: `AcceptedSubmission.command` carries the command parsed from the stored
message. When its ack was already posted (`chat_goal_reply.posted_reply`), the socket gets that ack back as a `done`,
so the client leaves its busy state. Replay can take over an unfinished operation without a live owner, even if the
ack was posted but the separate pause outcome was not. A handler
that fails after the commit sends a non-fatal `error` frame (the message is stored, and the start may already have
committed, so the text tells the user to send `/goal status` before trying again). Typing the command again is a new message with a
new `client_submission_id`, so it starts a second goal or gets the busy reply.

### Provider path

`accept_channel_event` parses `event.text` untouched, because the receipt fingerprint includes the text and has to be the
one every delivery carries. WhatsApp Personal and Zalo Personal sources, events with media or attachments and kinds other
than `text` give no command and stay plain turns. The command is handled after sender authorization, the receipt
reservation, the chat binding and the Personal early return, and before `charge_conversation_quota`; it writes nothing to
the web transcript and enqueues no turn. The handler (`_run_goal`) runs after the acceptance transaction committed, also
on a replay, under the key `im:` plus a SHA-256 of the config id, provider and event key, so a provider redelivery repairs
a crash after the commit without a second task or acknowledgement. Recovery uses the original reply session even
when a provider filters redeliveries. The reply is a completed conversation-less gateway row
(`routing_reason` `chat_reply`, `create_chat_reply_source`) with one `im` report intent pinned to the chat's reply
session, delivered by `gateway_report_relay`. For a direct message the reply session is the provider chat, not the
sender's canonical web session; for a group it is the group session. The row names the sender, because a private Zalo Bot
reply session only accepts a report from its own user. A failing handler is logged by exception type and never fails the
webhook. A provider module that calls `is_channel_event_replay` before accepting (Slack and Feishu do) returns on a replay
and never re-runs the handler.

### End notice

`chat_goal_reply.post_end_notice(task_id, claim_token, end, note)` posts one message to the chat a goal was started from, for
every end of a claim that no person stopped. `GoalEnd` (`task_lease.py`) names them:

- `complete`: the goal finished.
- `guest_stopped`: the guest's goal is paused, blocked, usage limited or budget limited.
- `ceiling`: the goal ran past `TASK_RUN_BUDGET_SECONDS` or stalled for `TASK_GOAL_STALL_SECONDS`.
- `not_started`: the start failed, or no goal appeared before `TASK_GOAL_START_DEADLINE_SECONDS`.
- `lease_expired`: the recovery pass returned a lapsed claim to `pending`.

The call comes from the settle sites, after the settle committed and only when it won the claim-token fence:
`task_goal_supervisor` (`_complete`, and `_release` for the guest-stopped, ceiling and not-started ends),
`task_executor._release`, and `task_lease.recover_expired_leases`, for which `task_dao.recover_expired` returns each
recovered task's `origin_session_id` and the lapsed claim token (`RecoveredTask`). A settle that lost the fence posts
nothing. The chat pause and the stops behind `PATCH`, `manage_tasks` `update_status` and `delete` post no notice: those
paths already tell the person.

The key is `goal-end:<claim token>`, so one claim posts at most one notice and each attempt of a task gets its own. A task
with no `origin_session_id`, or whose chat, agent or sender is gone, is skipped. The text is a fixed template for the end,
the task title (80 characters) and, when the guest left a status note, that note after `Latest note from the agent:`. The
note is redacted (`response_guard(...).redact`, which hides the agent's configured model ids) and then cut to
`NOTE_MAX_CHARS` (500); the `not_started` and `lease_expired` notices carry none. No exception text reaches a chat. A
notice is best effort: a failure is logged by exception type and never changes the settled row. In a web session the
notice is an assistant message with a `done` frame that carries its own ids, as for the ack; in a provider chat it is a
gateway row with a pinned `im` intent.

### Limits

- The goal sees only the objective, not the chat history (the session is new for every attempt, as for any task goal). The
  goal text is the title followed by the objective, as for any task, so an objective a few characters under 16,000 is
  still cut with the marker described under Start.
- The chat shows the acknowledgement and one end notice. The goal's own first-run reply is not shown there.
- Notices are best effort. A WhatsApp Cloud chat takes a free-form message only inside its 24-hour reply window
  ([channels](channels.md#inbound-acceptance)), so a notice that comes later is not delivered.
- Nothing queues: at the tier's goal limit a start creates nothing.
- A pause or cancel stops the goal from continuing but not the agent turn already running: that turn can finish its
  tool and model calls (measured: up to about 40 seconds in one run), while the goal stays `paused` and no new turn
  starts. The pause reply says so. Aborting the in-flight run as well is a possible follow-up.
- WhatsApp Personal, Zalo Personal and any message with media or attachments are plain turns.
- A message typed in web-e into a provider or agent session is a plain turn: only a web session reads commands.
- A brand-new chat whose first message is a command is titled `/goal ...`.
- web-e needs no change: the ack and the notice are ordinary assistant messages.

## Chat side questions

`/btw <question>`, or `/side`, asks the guest about a chat beside its turns (surfaces and limits:
[channels](channels.md#side-questions-btw-and-side)). It is not a turn: there is no `gateway_messages` row for the
question, no lane and no `chunk`, and the web socket gets no `status` `thinking` frame.

`chat_side_command.py` parses the command. `chat_submissions.accept_submission` and
`channels/submissions.accept_channel_event` call `chat_side_question.record_side_question` in the transaction that
accepts the message. It inserts one `chat_side_questions` row and either leaves it open or, for a fixed reply, stores
the answer at once. The partial unique index `uq_chat_side_questions_open` allows one open row per member and agent.
After the commit the accepting process runs `answer_side_question`:

- It waits for one of two slots per guest and engine process (`GUEST_SLOTS`), then for one of the eight the process has,
  one per thread of `SIDE_QUESTION_LANE`. Both waits count against the question's 300 seconds (`ANSWER_SECONDS`).
- `ask_side_question` runs the adapter with `op: side_question` on the threads of that lane, so it does not wait for
  turns. The adapter sends one `chat.send` whose text is `/btw <question>` to the guest session of the
  chat: the reply binding for a web chat and for a direct message (whose turns run in the canonical web session), the
  session id for a group. A slash that starts a word in the question gets a leading U+200B, or OpenClaw would read
  `/model` or `/think` there as a directive and change the chat's settings; the control characters OpenClaw deletes
  before it looks for directives are deleted first. On the deadline the adapter aborts that
  run by its id, which leaves the running turn alone. It does not reconnect: a lost socket fails the question.
- The answer is redacted like any reply. The reply, `finished_at` and, for a provider chat, the gateway row and its
  `im` intent commit together, under the lock a clear takes, so a cleared chat gets no answer. The organization is
  locked before the agent, the order of an access change, so the two cannot deadlock. The asker must still have access,
  and an answer from a guest conversation the chat no longer has is replaced by the "ask again" text.
- While the runtime cleanup of a company transfer is pending (423), nobody can tell who may read the answer. The answer
  is dropped, the question stays open, and the recovery pass tries again every 60 seconds (`RETRY_SECONDS`).

A guest below OpenClaw 2026.12.18 is sent nothing (`gateway_outdated`): 2026.12.17 answers a side question without the
agent's instructions and ignores its timeout. OpenClaw's own words for a failure go neither to the chat nor to the log,
which gets the code.

OpenClaw 2026.12.21 refuses a side question when the chat's history leaves no room for it, and its words ask for
`/compact`, which no chat member can run. The adapter recognises them (`side_chat_too_large`), and the chat gets "This
chat is too long for a side question. Send your question as a normal message." In a lab (2026-12-26, mock provider,
six messages of 65,000 characters each) the side question was refused and the next ordinary turn was answered.

A process that shuts down hands its open question to the recovery pass by setting `expires_at` to now; one that dies
leaves it to expire after 420 seconds (`EXPIRY_SECONDS`). The `chat_side_question` worker loop answers expired rows with
"ask again" once and never asks the guest a second time.

On the wire the echo of the question is a user `done` whose `turn_id` is its own `message_id`, and the answer is an
assistant `done` whose `message_id`, `entry_id` and `turn_id` are the answer's id and whose `client_submission_id` is the
question's. A resent submission is never asked or charged again and gets a stored answer back. History rows of both
carry `side_question_id`, the `message_id` of the question; a question that ended without an answer, because the asker
had lost access, carries none, so web-e does not wait for one. Readers that feed chat history to an agent leave both rows
out: the `on_message` triggers (`trigger_runtime/message_watch.py`) and the OKR outreach context.

Limits:

- OpenClaw answers from the saved conversation with the session's model. It may run read-only tools; a call that would
  change files or state is refused. A session on the Codex harness keeps that harness's own tools, writes included
  (OpenClaw's `docs/tools/btw.md`, not run). The engine does not block that.
- A side question uses the primary model even while the turn runs on a fallback, and it is missing from the session's
  usage totals.
- During a rollout an engine process that does not know the command queues it as an ordinary turn.

## Delayed terminal assistant replies

The required worker loop `openclaw_delayed_replies` reads the pinned OpenClaw
2026.11.1 `agents/main/agent/openclaw-agent.sqlite` below the agent's mounted data
root. It opens SQLite read-only against the live WAL; it does not copy only the
main database, use `immutable`, extend the native socket lifetime or invoke a model.
On a Mac development host OpenClaw 2026.12.18 has a rollback journal instead of a WAL, and a
read during a commit can fail; the next pass reads again ([OpenClaw updates](openclaw-updates.md)).
It pages groups of 20 agents, reading up to 100 transcript rows per binding over
one contained connection per agent. Each sweep has a two-second budget checked
between agent groups, with a two-second scan interval and per-query read deadline.
Unchanged empty bindings skip authorization locks and cursor writes unless receipts
are pending or the sixty-second backstop is due. A page without pending media and
without a publishable row moves the cursor by compare-and-set, with no
authorization and no lock on the agent; every other page takes the authorized
path. Change hints cover both open database and WAL descriptors. A durable cursor
for each physical session avoids replaying history and still sees later rows
appended to an older physical session.

Only independent assistant `stop`/`end_turn` messages are recovered. Any run UUID
already present in that agent's gateway queue is excluded in every queue status.

Two kinds of reply are read past, and never posted: OpenClaw shows them to nobody.

- A bare `NO_REPLY` (trimmed, in any case), the answer OpenClaw asks of an agent that has nothing to
  tell the user. If the model marked one part of its message as the answer and the rest as a comment,
  as OpenAI's models can, only the answer counts, and a silent one takes the comment with it.
- The reply in an `announce:` run whose row says `display: false`: a helper of the agent finished,
  and its result was for the agent alone. `display: false` by itself is not enough. OpenClaw also
  puts it on the result of an automation in the chat's session, and that one is posted.

Native completion remains first-report-wins. Recovered messages use a deterministic
UUID derived from binding and transcript event identity. Receipt, chat write and
cursor commit atomically. Current and historical configured model references pass
through `response_guard` redaction before persistence and publication.

Canonical `MEDIA:` references may attach regular files below `media/` or
`workspace/` only. Component-by-component nofollow opens reject symlinks and special
files. Missing media stays on a durable receipt retry queue; bounded retries enrich
the same assistant UUID once the file exists, without rescanning the transcript.
Publication intent is durable too. `done` is sent after the chat commit, using the
same UUID for enrichment and retries; a process crash between send and acknowledgement
can repeat a transport event, so message UUID deduplication remains necessary.

Each scan makes one publication attempt per pending receipt, and only a retryable
`RoutingOutcome` (`retryable_drop`: a skipped socket, a failed send that did not
evict, a remote publish error or a failed publication) leaves `publish_pending` set.
A send that raised counts as a failed publication; database errors and cancellation
are not drops, propagate to the scan's failure boundary and spend no attempt. A drop
that was only evictions (the client reconnects and refetches history), a delivery and
a send with no live target clear the flag at once. Attempts are counted per receipt in
process memory on the `DelayedReplyRecovery` instance, like the idle hints: the count
survives laps while the receipt stays pending, even when its binding's transcript cannot
be read or it is unauthorized for a while. At the end of each lap the counts of receipts
the table no longer holds as pending (a clear or transfer deleted the binding, or the
flag was cleared) are dropped, judged by a query over only the tracked receipts and not
by the page the scan happened to read. `MAX_PUBLISH_ATTEMPTS` is 5, the first send
included, spaced by the two-second scan interval: nothing sleeps inside a transaction,
so a failing receipt neither delays the others nor holds locks between attempts. After
the fifth retryable drop the flag stays set, one warning is logged, and that instance
sends nothing more for the receipt, takes no authorization locks for it and does not
reread the transcript on its account, until a media enrichment rewrites it (a fresh
count) or the process restarts. A restarted worker retries the same message UUID with a
fresh count of 5.
Exhausted receipts are left out of the pending query before it ranks and limits each
binding to its oldest 20, so any number of them never hides a newer reply on the same
binding: the newer reply publishes while the exhausted ones wait for a restart.

Persistence and publication reauthorize under shared tenant/user locks followed by
agent, session and binding locks. Owner/tenant changes, including transfer away and
back, revoke the epoch transactionally. Session scope changes or deletion and raw
history deletion revoke it too; the clear DAO explicitly revokes even empty history.
Every attempt, not only the first, authorizes, re-reads that exact receipt by binding
and message, sends and clears in one locked transaction, so a clear or transfer committed between persistence
and publication, or between two attempts, suppresses the obsolete send. A new claim
gets a fresh guest key, preventing old replies from entering the new epoch. Sends
filter by the bound user.

These tables and triggers are **fresh-baseline only**; no existing-database upgrade
is supplied. Historical unbound replies have no trustworthy dispatch ownership
snapshot and are deliberately unrecoverable by this worker. The original missing
reply incident therefore will not be recovered automatically. The first new bound
claim also starts a fresh guest transcript key. Only locally mounted pinned guest
SQLite storage is supported; other guest storage/schema layouts need a separate
adapter. No historical ownership backfill or guest context migration is included.

## Realtime recovery after a Redis drop

The pub/sub subscriber waits between failed subscribes with jittered, capped
`ReconnectBackoff` delays that start over once a subscription has stayed healthy;
there is no fixed sleep. After a resubscribe `ConnectionManager.close_local_connections`
withdraws every local socket from delivery and presence synchronously, as stalled-send
eviction does, so the subscriber handles the next event at once. The sockets are then
closed with `RESUBSCRIBE_CLOSE_CODE` (1012) in owned tasks, each step under
`EVICTION_CLOSE_TIMEOUT_SECONDS`, and `drain_evictions()` lets them finish or hit
their bounds in the `realtime` shutdown step before the Redis and database pools
close. A client that receives 1012 reconnects with jitter and refetches history, which
is also how it recovers what the dropped subscription lost. A socket that stayed
connected gets a delayed reply through the capped same-UUID retry above.

## Focused verification

Run from `engine/`:

```bash
node --test tests/openclaw_gateway_rpc.test.mjs
uv run pytest tests/test_openclaw_gateway_rpc.py tests/test_openclaw_shared_dispatch.py \
  tests/test_openclaw_dispatch_reconciler.py tests/test_gateway_report_relay.py
CHAT_SUBMISSION_TEST_DATABASE_URL='<isolated QA database>' uv run pytest \
  tests/test_shared_gateway_postgres.py tests/test_shared_gateway_surface.py \
  tests/test_openclaw_native_dispatch_postgres.py
CHAT_SUBMISSION_TEST_DATABASE_URL='<isolated QA database>' uv run pytest \
  tests/test_openclaw_delayed_replies.py tests/test_openclaw_delayed_reply_scans.py \
  tests/test_openclaw_delayed_replies_postgres.py
```

PostgreSQL tests create and drop unique schemas and exercise competing claims,
native settlement lock order, stale-owner refusal and authenticated HTTP reports.
Adapter tests use a fake WebSocket implementation. These are verification commands, not
evidence that they passed in a deployment, and they do not prove live provider
delivery or session continuity.

`tests/manual_openclaw_gateway_rpc.py` is a separate disposable real-Gateway probe
using the already-present pinned image and a local fake provider, without an
existing guest or engine database. A live continuity check must inspect the
provider's second request for the first human input and assistant response, and
confirm both are absent from a request using another key. Admission responses or
source inspection alone do not establish context retention.

## Upgrade notes

### Unreleased: one private conversation per user and agent

- Each user has one private conversation per agent. The shared agent
  conversation is gone. Workspace, memory files, skills, credentials and MCP
  servers stay shared per agent.
- Only company admins (`org_admin`) can read other users' conversations, and only
  read-only. Agent creators, `agent_admin` and `platform_admin` lose list, view,
  rename and delete of other users' sessions, including group IM sessions owned by
  another sender and agent-to-agent sessions where their agent is the peer.
- Trigger and tool messages addressed to a user now land in that user's own
  conversation.
- API: 409 `session_read_only` replaces `session_archived`, 409
  `canonical_session_required` replaces `shared_session_required`, and
  `SessionOut` gains `writable`.
- Fresh baseline only: `personal_burst_batches` and `personal_busy_notices` rename
  `shared_session_id` to `transcript_session_id`, and `bind_openclaw_reply` accepts
  `web` sessions only. There is no upgrade path. Deploy on a new database and
  recreate dev and staging databases.
