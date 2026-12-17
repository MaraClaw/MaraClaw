# Zalo Personal subprocess bridge

Node 26 ESM bridge pinned to `zca-js` **2.4.0**, upstream commit
`602ff32d8b1f352631aa99f53a9fa206d896c3e1`. This uses personal Zalo QR login, not an OA API.
One subprocess owns one account and one live listener. Python owns durable credentials,
the exclusive account lease, sender authorization, inbox deduplication and retry policy.

```sh
cd engine/connectors/zalo_personal
npm ci --ignore-scripts
npm test
npm start
```

From the repository root, invoke `node engine/connectors/zalo_personal/dist/src/bridge.js` after building, with dedicated
stdin/stdout pipes. The main thread owns framing, authentication, lease enforcement and
worker termination. Only the worker imports the SDK. Worker stdout/stderr are captured
and discarded, including unexpected SDK console output and errors. Neither QR images
nor credentials are written to disk. Do not log raw protocol frames in the caller.

An optional `--worker-heap-mb=<MiB>` argument (1-99999) sets the SDK worker's V8
old-generation limit; the parent passes it at spawn, and without it Node's defaults apply.
A worker that exceeds it, like any worker that dies, ends only this process: it writes
`closed` with `transport_failed` when the init token is known and exits.

`npm test` builds and tests the production SDK adapter through its typed client seam,
plus the real supervisor over subprocess pipes. It never contacts a live Zalo account.
The SDK's published root declaration re-exports an extensionless directory, which is
incompatible with NodeNext. The compiler's `paths` entry resolves to the SDK's own
shipped `dist/index.d.ts`; emitted imports still use the unchanged `zca-js` package.

## Wire contract

UTF-8 NDJSON, exactly one JSON object per line. Both directions are capped at
**1,048,576 bytes excluding LF**, before decoding/parsing. Invalid UTF-8, invalid JSON,
unknown keys, missing fields and out-of-range values close the bridge. No banners or
diagnostics appear on stdout. A final `closed` frame is sent when an init token is known;
EOF before init can exit without a frame. Never infer successful delivery from exit code.

Every frame has mandatory `id: string` (1..256 UTF-16 code units) and `token: string`
(1..512 code units). Generate a fresh cryptographic token for each run. It must match
the init token on every later frame; comparison uses constant-time byte comparison.
Parent IDs identify envelopes. Child IDs are fresh UUIDs; `creds_set.id` is the request
ID that the persistence acknowledgment must reference. `command_id` identifies sends
independently of envelope IDs. Unknown or repeated persistence acknowledgments are fatal.

Provider account, sender and thread IDs are decimal strings of 1..64 digits. Other
correlation/message IDs are nonempty strings of at most 256 code units. `lease_ms` is
an integer in **1..120000**. Outgoing `text` is nonblank, at most **2000 Unicode code
points** (and at most 4000 UTF-16 code units). Python must split outgoing text at the
same 2000-code-point boundary. Incoming text is preserved up to 131072 UTF-16 code units;
invalid or oversized provider messages are discarded.

All schemas below are strict: the displayed fields plus `id` and `token` are the entire
frame. The initialization cadence and media options are optional.

### Parent to child

```ts
{ id, token, type: "init", lease_ms: number, credentials: string | null,
  keepalive_interval_ms?: number, media_allowed_hosts?: string[],
  media_transfer_timeout_ms?: 120000 }
{ id, token, type: "lease", lease_ms: number }
{ id, token, type: "shutdown" }
{ id, token, type: "result", request_id: string, ok: boolean }
{ id, token, type: "send", command_id: string, thread_id: string, text: string,
  attachment?: { transfer_id: string, filename: string, kind: "image" | "file",
    size: number, sha256: string } }
{ id, token, type: "typing", thread_id: string }
```

Send init first, within 15 seconds of launch, exactly once. `credentials: null` requests
`Zalo.loginQR({}, callback)`. A nonnull string (at most 768000 code units) must contain
the opaque JSON previously returned in `creds_set`. It is parsed as:

```ts
{
  cookie: Array<{ key: string, value: string, domain: string, ...cookieJsonFields }>,
  imei: string,
  userAgent: string
}
```

The top-level credentials object is strict. Cookie entries preserve JSON cookie fields;
`key` and `domain` must be nonempty, `value` must be a string. There must be 1..512 cookies.
`imei` is 1..512 code units and `userAgent` 1..4096. Restore calls `Zalo.login(credentials)`
once. Invalid stored JSON or credential schema closes with `login_failed`. Every
unclassified SDK restore exception closes with `transport_failed`; provider codes and
localized messages do not reliably establish credential revocation. There is no QR
fallback or reconnect loop. The parent owns recovery and preserves stored credentials
on transport failures.

Renew the lease before expiry; each lease replaces its deadline relative to receipt.
Lease renewal does not extend QR expiry, credential acknowledgment or login deadlines.
The parent must stop renewing when it loses its database lease. Shutdown, stdin EOF,
SIGINT and SIGTERM revoke intake and close the listener. An independent main-thread
watchdog terminates even an unresponsive worker after 2 seconds, with a final process
exit bound of 1 further second. A parent should still bound its own process wait/kill.

### Child to parent

```ts
{ id, token, type: "qr", value: string, expires_at: string }
{ id, token, type: "creds_set", creds: string }
{ id, token, type: "identity", account_id: string }
{ id, token, type: "ready" }
{ id, token, type: "drain" }
{ id, token, type: "heartbeat", ok: boolean }
{ id, token, type: "message", message_id: string, sender_id: string,
  thread_id: string, from_me: boolean, timestamp: number, text: string,
  media?: { source_id: string, kind: "image" | "file", filename: string } }
{ id, token, type: "send_result", command_id: string, message_id: string,
  outcome: "accepted" | "rejected" | "uncertain" }
{ id, token, type: "closed", reason:
  "shutdown" | "lease_expired" | "protocol_error" | "login_failed" |
  "auth_store_failed" | "transport_failed" | "qr_expired" | "qr_declined" |
  "session_replaced" | "drained" }
```

`qr.value` is canonical base64 PNG (maximum 768000 code units), with the PNG signature
and no data-URL prefix. It is the SDK's `QRCodeGenerated.data.image`, never the raw QR
code or SDK token. `expires_at` is UTC ISO 8601, 100 seconds after generation, matching
the pinned SDK's local lifetime. Generated callbacks replace the displayed image.
Clear the displayed QR on `closed`, `identity`, or the advertised expiry, whichever is
first. SDK expiry/decline events abort and close the run; a local timer also enforces
expiry when the callback does not arrive. There is no automatic regeneration.

On both login paths the pinned SDK detects Zalo Web's current API type and version before
its login request; the bridge sets neither `apiType` nor `apiVersion`. The SDK loads
`https://chat.zalo.me/` with the session cookies and reads both values from the
`zalo-chat-static.*` scripts that page references, so the worker needs outbound HTTPS to
those hosts. A QR login does this after the scan. If detection fails, the SDK falls back
to its built-in values and login continues. The SDK sets no timeout on these requests: a
QR login runs them under its still-armed 100-second QR timer, and every login under the
120-second deadline below.

Only after `loginQR`/`login` resolves does the bridge serialize the resolved API context's
`cookie.toJSON().cookies`, `imei` and `userAgent`. `GotLoginInfo` does not persist anything.
The `creds_set.creds` string is at most 768000 code units and must fit the byte frame cap.
**Durably store it before replying** with `result.request_id = creds_set.id, ok = true`.
The bridge waits up to 15 seconds for that exact acknowledgment. `ok = false` or timeout
closes with `auth_store_failed`. Neither identity nor listener startup nor intake can
precede successful acknowledgment, including restored logins.

Then `identity.account_id` comes from synchronous, authoritative `api.getOwnId()`.
The listener starts with `retryOnClose: false`; `ready` means its `connected` event fired.
Login through listener connection has a 120-second deadline: restored login closes
with `transport_failed`, fresh QR login with `login_failed`. Listener `disconnected`
and `closed` codes 3000 (duplicate) and 3003 (kick) close with `session_replaced`;
other codes close with `transport_failed`. Duplicate close events terminate only once.
Listener `error` may originate in a per-message processor: it triggers transport
recovery, never an auth-revocation inference, without exposing the raw error/event.
Intake accepts only live private `ThreadType.User` messages with supported current
text or media content and a valid millisecond timestamp. Groups, self messages and
history are excluded. Unknown attachment shapes and quoted or thumbnail-only content
are not treated as original files.
`sender_id` is `data.uidFrom`, `thread_id` is the SDK thread ID, `from_me` is always false,
and `timestamp` is integer Unix **seconds**, converted from SDK milliseconds. Python
must authorize the bound sender; neither contacts nor display names establish ownership.
The SDK has no provider acknowledgment/replay for receive, so this is live intake only.

After `ready`, keepalive calls use `init.keepalive_interval_ms`: an integer in
**60000..1800000 milliseconds**, default **300000 milliseconds** (5 minutes). This is
an explicit operator cadence; the SDK's `settings.keepalive.keepalive_duration` has
unknown units and is never used. Each `api.keepAlive()` settles before a new interval
timer is armed; calls never overlap. A stuck call closes with `transport_failed` after
15 seconds and emits `heartbeat.ok = false`; it cannot release capacity for another
call. Settled failures emit `false`, successes emit `true` and reset the failure streak.
Three consecutive settled failures close with `transport_failed`.

After every settled keepalive, including failures, the bridge snapshots the current
context credentials: the SDK can mutate its cookie jar from error responses too.
A changed snapshot emits `creds_set` after ready using the same exact-ID, 15-second
durable ACK contract. Commits are serialized; only an ACKed snapshot becomes the
comparison baseline. The jar is re-read after ACK to capture mutations from requests
already in flight. Further heartbeat emission/scheduling and new provider sends/typing
are gated until all changed snapshots are ACKed. Intake is discarded during the commit
barrier. New sends during the barrier are `rejected` without dispatch; existing send
outcomes and replay history remain intact. Refresh NACK or timeout closes with
`auth_store_failed`; the parent preserves the previous stored credentials on refresh
failure. The original startup persistence barrier remains mandatory.

Typing is a best-effort pulse requested only by a parent `typing` frame for a peer the
parent has already authorized. The child never auto-types for inbound messages. After
ready and outside a credential commit, it calls
`api.sendTypingEvent(thread_id, ThreadType.User)`. Pulses are limited to one per peer
per 4 seconds, at most 4 unsettled provider calls and 1000 tracked peers. When full,
new peers are refused unless entries whose 4-second window expired can be evicted;
the map is never cleared to bypass a live rate limit. Unsettled calls keep their slots
until actual settlement, without a local deadline freeing capacity. Errors are
contained without raw logging or affecting sends. The provider has no explicit stop
API: closing the bridge prevents every future pulse and ignores late completions.

Text sends call `api.sendMessage(text, thread_id, ThreadType.User)` exactly once per new
command. `accepted` requires a nonnull `response.message.msgId`, converted to a decimal
string without accepting an unsafe JS integer; SDK big-integer JSON values preserve
their decimal representation. Attachment acknowledgments do not count. Missing message
acknowledgment, an exception after dispatch, a 15-second send deadline or disconnect
produces `uncertain`, with `message_id: ""`. `rejected` means no SDK send was dispatched
(not ready, credential commit pending, 32 SDK calls still in flight or the 10000-command ledger full), also with an empty message ID. Timed-out
SDK calls retain their in-flight slots until their promises actually settle. Accepted means
SDK acceptance, not proof the recipient read the message.

Identical command-ID replays do not dispatch again: pending replays await the original
result; completed replays repeat that result. Reusing a command ID with different text
or thread closes with `protocol_error`; pending sends become uncertain. The ledger
holds at most 10000 commands per run and never evicts deduplication history. When it
holds 9744 (10000 minus a reserve of 256 for commands the parent already has in transit)
the bridge sends one `drain` frame and keeps answering replays and accepting fresh
commands within the reserve. The parent then sends no new command, lets the ones in
flight finish, keeps renewing the lease and sends `shutdown` once nothing is in flight.
A retiring bridge closes with `drained` only if every command it received already has a
result; otherwise it resolves the rest `uncertain` and closes with `transport_failed`.
The parent counts `drained` as an orderly handoff only if it asked for it, the process
exits by itself with status 0 within 3 seconds and no command it dispatched is left
unanswered; anything else, a bridge it has to kill included, is a transport failure.
A parent that ignores `drain` still reaches 10000: from then on every fresh command is
answered `rejected`, never dispatched or stored, replays are still answered, no command ID
is evicted and the connection stays open. The ledger is intentionally not durable across runs. Malformed send frames fail schema
validation and close with `protocol_error`; they never reach the SDK. The bridge never
retries an uncertain send. If a worker dies or must be forcibly terminated, the parent
must classify all commands without a terminal result as uncertain, even if only `closed`
is received.

## Private file transfer

An inbound offer contains a digest identifying the current provider descriptor; its
original URL remains in a bounded, expiring map inside the worker. Python authorizes
the sender before requesting it. Downloads require exact trusted HTTPS hosts from
`init.media_allowed_hosts` (default empty), public DNS addresses pinned to the socket,
per-hop redirect checks and cookies selected for the full destination URL. The SDK's
generic content type does not establish which undocumented payload variants contain
original files. Unsupported variants are skipped rather than replaced with thumbnails.

Transfer frames carry the usual `id` and `token` plus these fields:

```ts
// Parent requests an offered attachment; the child sends chunks and an end frame.
{ type: "media_get", transfer_id, message_id, source_id, limit }
// Parent stages reply bytes; child acknowledges phase "receiving", then "complete".
{ type: "media_put", transfer_id, size, sha256 }
{ type: "media_ready", transfer_id, phase: "receiving" | "complete" }
// Either direction: sequence-numbered bytes, acknowledgment and final digest.
{ type: "media_chunk", transfer_id, seq, data }
{ type: "media_ack", transfer_id, seq }
{ type: "media_end", transfer_id, size, sha256 }
{ type: "media_error", transfer_id, code }
```

`data` is canonical base64 of at most 65536 decoded bytes. An inbound download
reads the provider body only as far as the next chunk, holds one unacknowledged
chunk, computes `media_end`'s size and SHA-256 as it goes and closes the provider
body when the transfer ends early. At most two transfers
share a 100 MiB staging budget, with a fixed 120-second transfer deadline. Images
are limited to 10 MiB and other files to 50 MiB. Every transfer verifies size and
SHA-256 before use. Demultiplexed readers keep lease, heartbeat and credential
acknowledgments responsive during transfers. Closing the bridge discards staged data.

A file `send` references a completed staged transfer and has empty text. It calls
`api.sendMessage` once with a private Buffer attachment. JPEG, PNG and WebP metadata
comes from Sharp; other supported extensions use the ordinary file path. GIF output
is refused because its SDK route requires a separate thumbnail operation. A valid
single attachment acknowledgment counts even when `message` is null. Missing or
partial acknowledgment after dispatch is uncertain and is never automatically retried.
The file-send deadline is 120 seconds; text sends retain their 15-second deadline.

## Pinned source evidence

- [QR callback, PNG and 100-second timer](https://github.com/RFS-ADRENO/zca-js/blob/602ff32d8b1f352631aa99f53a9fa206d896c3e1/src/apis/loginQR.ts)
- [QR/credential login](https://github.com/RFS-ADRENO/zca-js/blob/602ff32d8b1f352631aa99f53a9fa206d896c3e1/src/zalo.ts)
- [API type and version detection](https://github.com/RFS-ADRENO/zca-js/blob/602ff32d8b1f352631aa99f53a9fa206d896c3e1/src/apiVersion.ts)
- [Authoritative identity](https://github.com/RFS-ADRENO/zca-js/blob/602ff32d8b1f352631aa99f53a9fa206d896c3e1/src/apis/getOwnId.ts)
- [Listener lifecycle and live message dispatch](https://github.com/RFS-ADRENO/zca-js/blob/602ff32d8b1f352631aa99f53a9fa206d896c3e1/src/apis/listen.ts)
- [Send acknowledgment shape](https://github.com/RFS-ADRENO/zca-js/blob/602ff32d8b1f352631aa99f53a9fa206d896c3e1/src/apis/sendMessage.ts)
