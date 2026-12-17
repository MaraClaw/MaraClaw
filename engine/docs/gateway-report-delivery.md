# Durable gateway report delivery

Native Gateway terminal responses are settled by the engine through
`settle_native_report` and `record_report`; the independent authenticated
`POST /api/gateway/report` API also uses `record_report`. The first winning
completion transaction persists the authoritative result and chat history.
A turn the adapter settled through `agent.wait` after a socket loss (`gateway.reconciled`, see
[`shared-openclaw-runtime.md`](shared-openclaw-runtime.md)) takes the same path as any terminal outcome.
Its terminal `timeout` always has empty text; the gateway's own "Request timed out before a response was
generated" message of a provider timeout arrives only as `gateway.error.message`. The settled wording does not
change, because `openclaw_routing._unanswered_notice` picks the notice of every terminal `error` or `timeout`
from the gateway fields alone: a queue withdrawal (`never_started`) settles with the queue-timeout or the
interrupted notice, any other timeout with "The agent timed out before completing this request."
The dispatch reconciler can also complete a delivered native source by adopting an
independently persisted successful recovery receipt through `adopt_recovered_report`.
The current reply binding, exact guest resume evidence (the restart-resume input and the
resumed run's transcript reply), published receipt and existing deterministic assistant must agree; media or publication pending keeps
the source delivered. Adoption fences the original claim's `delivered_at`, reuses
the assistant content and ID, and runs the same burst/last-seen/intent/deferred-wake
finalization without inserting a second assistant. Its completion notification uses
the original source turn ID and the existing assistant ID. It never replays native
input. Exact evidence and authorization are specified in
[`shared-openclaw-runtime.md`](shared-openclaw-runtime.md).
Other destinations are inferred at completion; human-lane IM turns persist
their independent provider intent atomically at enqueue. Claims require a completed
source message, so accepted pending turns cannot send early. Worker-enabled processes
run `gateway_report_relay` under `Runtime.tasks`; API-only and connector-only
processes do not. Runtime cancels and drains the relay before closing PostgreSQL.
The relay has a 300-second readiness progress budget: it beats after each claim
attempt, which first waits for a free delivery slot. A failed claim and the
delivery tasks never beat.
A claim batch takes due rows round-robin across tenants, each tenant's oldest first, and
at most `GATEWAY_REPORT_TENANT_CLAIM_LIMIT` rows per tenant, so one tenant's backlog cannot
crowd out another's replies. `FOR UPDATE SKIP LOCKED` stays: relays never wait on or
double-claim a row, and a row another relay holds still counts toward its tenant's cap
for that batch.

A claim also limits each IM provider, so one that slows down or times out cannot take every delivery slot from
the others. `GATEWAY_REPORT_PROVIDER_CLAIM_LIMIT` (default 5, minimum 1) is the most deliveries to one provider that
**one relay process** runs at once. The count is per process, not across replicas: each process counts only its own
in-flight deliveries, so a fleet of N worker processes can hold up to N times the limit on a provider, and the limit
caps nothing once it reaches the 20 slots of a process. It is read at claim time. Before each claim the relay tells
`claim_batch` how many rows each provider may still lease (the limit less its in-flight deliveries, never below zero).

- **Same statement as the lease.** The claim joins `chat_sessions` for IM destinations and takes a row's provider
  from the session's `source_channel` through a table the DAO is handed from `IM_PROVIDER_KEYS` in
  `channels/types.py`. That table and `configured_outbound` both come from `im_provider_key`, the one test of
  whether a channel can take a report and which `OutboundProvider` carries it, over every registered channel name
  and alias (`teams`, `ms_teams`, `msteams` and `microsoft_teams` are the one provider `microsoft_teams`; `zalo`
  and `zalo_personal` are `zalo_personal`; `zalo-bot` and `zalo_bot` are `zalo_bot`), so the claim and the
  delivery cannot disagree about an alias. A pending plan with the old Bot provider name also remains readable.
- **The channel is read as Python reads it.** The statement trims the characters `str.strip()` removes
  and normalizes the ASCII channel keys without relying on the database's locale. Tabs, no-break and ideographic
  spaces, mixed case and the Kelvin sign resolve to the same provider at claim and delivery time.
- **Skipped rows are untouched.** A row past its provider's allowance is filtered out before tenant ranking or
  locking: it is never leased, its `attempts` and `available_at` do not change, and it does not use up its tenant's
  cap (a saturated provider's backlog cannot hold the tenant's rank and keep a healthy provider's rows of the same
  tenant out of the batch). It stays due, and the next claim takes it once a delivery to its provider finishes and wakes
  the relay. The allowance is shared out one row per tenant at a time, oldest first, then the tenant cap and the
  batch limit apply as before. A row another relay holds still counts toward its provider's allowance for that batch,
  as it does toward its tenant's.
- **Not limited.** Agent destinations, IM intents whose session is gone, and sessions whose channel cannot take a
  report (`web`, `agent`, the skill-only `atlassian`, anything unregistered) belong to no provider
  and are never held back; they retry or end as before.
- **Release follows the lease.** The claim returns the bucket it charged as `provider_key` on the leased record,
  and the process gives that provider's slot back when the delivery finishes, even if the session was pointed at
  another channel in between. A failed claim charges no provider and returns every reserved slot.
- **Delivery stays in the leased bucket.** Before it prepares or sends, the delivery compares the provider its
  session resolves to now with the lease's `provider_key`, in the read before the preflight and again under the
  identity fence. If they differ, including a row leased with no bucket whose session now has a provider, nothing is
  sent: the attempt fails through the usual bounded retry, and the next claim charges the row to the provider it has
  by then. A provider's ceiling therefore also bounds the sends it receives.

Lease length, retry timing and jitter, attempt and age limits, `Retry-After`, at-least-once delivery and the
`progress.beat()` after each claim are unchanged.

`record_report` conceals the underlying model before `complete`: the result passes through
`response_identity.response_guard`, so the stored result, assistant transcript, `done` event, IM chunks and agent
forwards all read the same redacted text. The guard covers the turn's `guest_model_ref` and the agent's assigned
primary and fallback models (`provider/model`, `model` and trailing-path forms, with and without a `:tag`),
matched case-insensitively on token boundaries and replaced by `APP_NAME`. Provider names alone, short or plain-word
ids and user messages are untouched, completed rows are not rewritten, and nothing beyond those configured
identifiers is detected.

Completed rows outlive their payload only when `GATEWAY_MESSAGE_RETENTION_DAYS` is set (default 0 keeps everything;
1 to 6 are rejected at settings load). The `operational_log_retention` worker then clears `content` to `''` and
`result` to `NULL` on completed messages whose `completed_at` is older than the window, in batches of at most 5000,
oldest first, skipping locked rows. The row, its deliveries, its reply binding and its `guest_model_ref` stay, so
delayed-reply recovery still recognizes the run as native and still redacts the binding's model refs. A message with
a delivery that is neither delivered nor terminal is never reclaimed, so every claim still reloads its result. A
reclaimed row is listed with an empty content and no result.

Delivery rows grow without bound too. `GATEWAY_REPORT_DELIVERY_RETENTION_DAYS` (default 0 keeps everything) lets the same worker delete, in batches of at most 5000, deliveries whose `delivered_at` or `terminal_at` is older than the window. A delivery that is still pending, leased or waiting to retry, is never deleted, and the gateway message it reported stays. Once its delivery rows are gone a message no longer shows which destination it was relayed to.

PostgreSQL is the queue. Each batch claims at most 20 due intents using row locks
and skip-locked selection. Claims increment attempts and issue a new token with a
60-second lease. The worker holds at most 20 concurrent deliveries and refills
free slots without waiting for the slowest delivery; each attempt times out after
45 seconds. Token, strictly unexpired-lease and nonterminal predicates fence locks,
acknowledgements, retries and terminal writes. Claim validation also matches the
persisted message, destination kind/ID and tenant, preventing an in-memory claim
from redirecting an accepted intent. Local retry delays are exponential seconds,
capped at 300 seconds, until the attempt or age limit under Terminal outcomes ends the delivery. Valid provider
retry deadlines can extend that delay beyond 300 seconds and are persisted in `available_at`.
No Redis notification or process-local task is required for recovery.
After completion commits, `gateway_report_wake` signals the local relay and
publishes `gateway_report_relay:wake` through Redis for other worker processes.
Redis subscription reconnects with backoff; the one-second fallback scan remains
the recovery path for lost notifications. Partial-chunk completion also wakes the
pump, allowing the next persisted chunk to be claimed immediately.

## Agent destination

Model preparation and guest configuration happen outside the delivery transaction.
The relay then locks the valid claim and reloads the completed source and destination.
Short `FOR SHARE NOWAIT` locks stabilize the source message, relevant agents (in
UUID order) and IM session during validation; lock contention remains retryable.
No tenant locks or external I/O occur under these identity locks. Uncached reads
revalidate identity even when an advisory check before preparation failed.
Both agents must still match the intent's persisted tenant snapshot and original
sender relationship. Destination inbox insertion and intent acknowledgement share
one transaction. A failed acknowledgement raises and rolls back insertion and its
deferred native dispatch. The routing helper schedules execution only after commit. A crash before
commit leaves no destination row; a crash after commit leaves an acknowledged intent
and a durable pending gateway row that `openclaw_dispatch_reconciler` can recover
even if the dispatch notification was lost. This recovery never replays a row
already marked `delivered`; report-relay delivery retries are a separate queue.
Replies preserve the source message's conversation ID. Missing or empty IDs use
`gw_agent_{destination.id}_{message.agent_id}`, matching the previous publisher's
agent-to-agent conversation routing.

## IM destination

The relay validates the claim, source tenant snapshot and session ownership in a
short transaction and persists an immutable, versioned `im_plan` before its first
send. The plan contains the provider/account/destination snapshot, exact text chunks
and stable per-chunk keys, but no bearer credentials. Slack and Discord authenticate
the current credential snapshot outside the transaction to obtain the public bot
identity. The short transaction then checks that the configuration still matches
that snapshot; the send uses the same verified credentials. Rotation for the same
bot can resume delivery, while a changed destination or account is retryable rather
than silently redirecting the persisted answer. WeChat uses the paired bot ID and
secret stored by its login flow, not a stale token copied into extra configuration.

Each claim sends only `next_chunk`, with no database transaction held across HTTP.
A positive provider acknowledgement advances the cursor under the same lease/token
fence. The last advancement and `delivered_at` commit atomically; intermediate
advancements release the claim for the next chunk. Restart and later-chunk failure
do not replay already checkpointed chunks. Public strict/best-effort send helpers
remain separate from this durable relay transport.
`channels/outbound_http.py` pools outbound HTTP connections per event loop and
closes them at runtime shutdown. Feishu, Google Chat and Teams bearer tokens use
`im_token_cache`; a token-invalid response (Feishu business codes, HTTP 401 for
Google Chat and Teams) drops the cache entry and retries once, with the same
provider request key (`uuid` for Feishu, `requestId` for Google Chat). WeCom KF
inbound `sync_msg` uses the existing WeCom token cache with the same
single-refresh policy. These caches do not change delivery
fences or provider idempotency guarantees.
The current session channel must still normalize to a registered inbound IM channel
and have a nonblank external conversation ID. Web, agent, unknown and skill-only
channels remain retryable failures, never successful no-op acknowledgements.
The provider session must belong to the source agent (and therefore its revalidated
tenant), but need not equal the canonical transcript's conversation ID. The accepted
outbox destination, not the transcript ID, is the authority for where to send.

External delivery is **at least once**, not exactly once. A provider may accept a
chunk before the worker crashes or loses its lease, before its checkpoint commits.
After lease expiry another worker may send that chunk again. Documented request
keys are supplied for Discord, Feishu and Google Chat, within each provider's own
deduplication rules; they are not a universal exactly-once guarantee. Slack and
WhatsApp do not receive invented idempotency fields. Fencing prevents stale database
acknowledgements, not duplicate remote messages. No transaction spans network I/O;
tenant/session changes after validation cannot be atomically coordinated with a
remote provider. Destinations that have already moved or disappeared are not sent.

Cancellation propagates without acknowledging or rescheduling the active claim;
lease expiry permits restart recovery. Source deletion cascades its delivery rows;
tenant deletion cascades tenant-scoped intents.

## Terminal outcomes

Persisted identity absence or mismatch ends delivery without acknowledgement.
Under a valid claim and stabilized identity reads, the relay commits `terminal_at`
and one bounded `terminal_reason`: `source_agent_unavailable`,
`source_tenant_changed`, `destination_agent_unavailable`,
`destination_tenant_changed`, `destination_relationship_changed` (agent sender or
IM session ownership mismatch, or a Personal QR route that was revoked, replaced or
made unusable, see Personal QR expiry), or `destination_session_unavailable`. A separately
typed, conclusive rejection of the immutable message payload records `payload_rejected`.
A provider error that says the destination is gone (Slack `channel_not_found` and
`is_archived`, Discord `Unknown Channel`, typed `ProviderPermanentError` in
`channels/outbound_errors.py`) records `provider_permanent_error` on first sight.
Any other failure retries until `GATEWAY_REPORT_MAX_ATTEMPTS` attempts or
`GATEWAY_REPORT_MAX_AGE_HOURS` hours since `created_at`, then records
`attempts_exhausted` or `age_exhausted`; the limits apply only to a failing attempt,
never to one that delivers (a Personal QR report also spends them while it waits for the bridge, see Personal QR
expiry). A send the bridge may have dispatched ends as `dispatch_unconfirmed`. `failure_detail` (at most 200 characters) holds the
provider and its error code (`slack: channel_not_found`) or, for an unclassified
failure, only the exception type name. Every terminal row, failed ones included, is
eligible for the retention purge; a pending row never is.
Terminal intents are not reclaimed, retried, revived or rerouted; their lease and
token are cleared. Raw errors are never stored. [Bootstrap](../app/scripts/AGENTS.md#supported-legacy-upgrades)
upgrades the supported legacy delivery table in place. Existing rows keep their
delivery state and get the upgrade time as `created_at`, so pending rows start
with a full age-based retry window. The attempt limit still uses their stored
attempt count.

Missing source messages, incomplete/blank results and content changed during
preparation remain retryable, as do unusable channels, blank external conversation
IDs, missing configuration and credentials/authentication errors. Like unclassified
provider failures they retry with jittered backoff (half to all of a 1 s to 300 s
exponential step; a provider `Retry-After` may push a retry later) until the attempt or age
limit above. Identity
terminal decisions occur only before a provider attempt; an ambiguous send/checkpoint
result retains at-least-once recovery. Operators can inspect `attempts`, `available_at`,
`lease_expires_at`, `im_plan`, `next_chunk`, `delivered_at`, `terminal_reason`,
`failure_detail` and `terminal_at` to distinguish retries, progress, active leases, acknowledged deliveries
and terminal outcomes. Do not expose these internal payloads as public diagnostics.

### Personal QR expiry

WhatsApp Personal and Zalo Personal replies go through the bridge's send journal (`whatsapp_personal_sends`,
`zalo_personal_sends`, `zalo_personal_media_sends`), not a provider call, so a claim often learns only that the bridge
has not dispatched the chunk yet. Each claim counts toward `GATEWAY_REPORT_MAX_ATTEMPTS` for the current chunk.
While a send waits for the bridge or a Zalo route recovers, polls back off from 0.5–1 second to at most 30 seconds.
This gives a retiring bridge time to finish a file transfer. Identity contention still retries in 1–2 seconds.
Confirming a non-final personal chunk before either limit resets `attempts` for the next chunk. It never resets the
report's age. A claim that reaches either limit can count an existing acceptance but cannot start another send.

`gateway_report_relay_expiry.expire` settles the report in one transaction under its live claim: it retires the send of
the current chunk in the journal and writes the report's terminal state together, so a lease lost on the way rolls both
back. It needs no connected bridge. A claim that already holds a stored personal plan expires before the source,
destination or configuration is resolved, under the route the chunk was queued on, so a destination, tenant or
configuration that changed since cannot keep the queued send alive. Any other claim reaches it from the journal
enqueue: its guard locks the live claim and refuses one that reached a limit before it inserts the command, so a stale
worker cannot queue a send for a report that ended, even after the retention purge removed the finished row.

What the bridge did with the send decides the reason, and the report keeps it after the purge:

| Send of the current chunk | Report |
|---|---|
| none queued, `pending` or `cancelled` | `attempts_exhausted` or `age_exhausted`; a `pending` send is cancelled and stamped `finished_at`, so no reconnect can dispatch it |
| `dispatch_started` or `uncertain` | `dispatch_unconfirmed` with the journal state as `failure_detail`; the send is never cancelled or sent again, because the provider may have accepted it |
| `rejected` | `payload_rejected` |
| `accepted` | counted: the last chunk delivers the report; an earlier chunk advances `next_chunk` and ends the report with the limit's reason in the same write, so no further claim is scheduled |

A send the bridge closed as `uncertain` ends the report as `dispatch_unconfirmed` (`failure_detail`
`personal_send_uncertain`) even inside the limits, never as `payload_rejected`, which stays for a send the provider or
the bridge rejected. A report that ends for a reason of its own (the identity reasons above) cancels a send still
`pending` in that same transaction and leaves a started or answered one as it is. `dispatch_unconfirmed` is terminal:
nothing retries it. The journal row says what the bridge saw until its retention purge; the report keeps its reason
after it.

A personal route that the preflight or the journal refuses is a changed destination, not a rejected payload:
`personal_route_revoked`, `personal_route_invalid`, `personal_cloud_route_forbidden`, `personal_provider_forbidden`,
`personal_send_cancelled` (the bridge cancelled the queued send before dispatch), `zalo_route_revoked`,
`zalo_route_invalid`, `zalo_peer_unbound`, and `personal_target_changed` for a command whose journal row belongs to
another route. It is settled by the same `expire`, with `destination_relationship_changed` as the reason and the code as
`failure_detail`, so the table above applies to the send it leaves behind: a still `pending` send is cancelled with the
report, a started or uncertain one makes the report `dispatch_unconfirmed`, a confirmed chunk counts (the last one
delivers the report, an earlier one ends it in the same write) and a rejected one stays `payload_rejected`. A journal row
of another route is never cancelled. `payload_rejected` is kept for what the provider or the bridge rejected and for a
refusal of the content itself (`zalo_text_limit`, `zalo_media_source_invalid`, an unsupported file kind).
