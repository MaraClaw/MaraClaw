# Chat / IM channels

## Overview

MaraClaw connects digital employees to external chat products through **agent-scoped**
`channel_configs` rows. Each connector owns inbound delivery (webhook, stream, or
gateway) and optional proactive send via `send_channel_message`.

Shared package: **`app/services/channels/`** (types, config CRUD,
transactional submissions, redaction, Google Chat transport).

## Inbound Acceptance

Provider-native message/event IDs identify inbound submissions in
`channel_event_receipts`, scoped by channel configuration and provider. Redis claims and
other cache hints are not the acceptance authority. Receipts survive transcript deletion
and remain for the lifetime of the channel configuration.

`channels/submissions.py` rechecks configuration, sender identity, company status,
and agent access before accepting or replaying an event. Matching accepted replays
do not consume quota or require model availability again. New submissions enforce
agent expiry and charge the actual sender's conversation quota.

Receipt reservation, transcript persistence, quota charging, guest enqueue, and the
originating IM reply intent commit together. A failed transaction leaves the event
retryable. Distinct native event IDs remain distinct even when text is identical.
A `/goal` command and a side question are the exceptions: they are consumed, not queued (see
[The `/goal` command](#the-goal-command) and [Side questions](#side-questions-btw-and-side)).
A direct message is transcribed in the linked sender's canonical session
(`binding.bind_channel_conversation` calls `ensure_canonical_session`) and answered
through its provider-specific reply session. Unlinked senders are rejected, and the
user message is published to the owner only. Personal WhatsApp bursts use the
creator's canonical session as `transcript_session_id`; `channels/submissions.py`
ensures that session before the acceptance transaction opens. Group conversations
retain their separate session routing.

`CHANNEL_MEDIA_MAX_ATTACHMENTS` (1 to 10, default 10) bounds the attachments the engine
fetches from one native message on Slack, Feishu, DingTalk, Google Chat, Teams, Discord,
WeCom and WeChat. The first attachments in provider order are kept; an oversized one keeps
its slot, so a later file is never fetched to fill it. Skipped attachments cost no
credential lookup, download, decryption or workspace write. The transcript and the model
content each carry one skipped-files notice, and text after the cutoff, including text
interleaved with images in a rich post, is kept. The receipt fingerprint still covers
every original attachment ID, so a retry that changes only a skipped attachment conflicts
with the durable receipt. Personal Zalo, Telegram and WhatsApp media keep their own limits.

Discord slash commands with files commit to `discord_interaction_intakes` before the type 5 callback.
The callback is sent within Discord's three seconds counted from the webhook's entry, database work included; one
not sent in time is left to the worker. A repeated delivery of a refused command answers `502` again, and the
application ID or a resolved attachment that does not match the command answers `400` before anything is written.
An empty `202` does not mean a chat turn exists. The `discord_intake` worker checks Discord's acknowledgement
separately from the channel receipt, resumes at the first file without a recorded outcome, and submits through
`accept_channel_event`. A lost callback response can be reconciled by an already-acknowledged response (`40060`).
An expired file gets a skip note; unfinished intake beyond the interaction's 15-minute lifetime expires. Terminal
rows keep the identity and outcome, not the callback token or file descriptors. Text commands and Gateway messages
do not use this queue.

DingTalk media messages (picture, voice, video, file, rich text) commit to `dingtalk_media_intakes` before the SDK
acknowledgment, because DingTalk pushes a bot message once and does not send it again. The callback authorizes the
sender and the stream source, records the message's descriptors, receipt fingerprint and source identity (the channel,
the agent and the app key; never an app secret) and acknowledges; it downloads nothing. Authorization, the event key
and the insert share one transaction, so the channel stays locked until the row has committed and no text message with
the same native ID can take the key in between. The intake then owns the key in any phase (a settled row included), and
a text message under it is refused like any other conflicting message. A failed write, or a message that conflicts with
the one already recorded under its key, answers the SDK with an error code. The `dingtalk_intake`
worker re-reads the channel, so a secret rotated under the same app key keeps the work while another app key, agent
or connection mode ends it (`channel_changed`). It resumes at the first file without a recorded outcome, in provider
order, and submits through `accept_channel_event`. A download that keeps failing is left out with a note on the last
attempt; a storage quota failure ends the intake with its own reason instead of becoming a note; unfinished intake
older than 24 hours expires. Terminal rows keep the identity and outcome, not the descriptors. Text messages do not
use this queue.

`CHANNEL_MEDIA_ACK_BUDGET_SECONDS` (above 0 up to 30, default 2) bounds the wall-clock time a Slack,
Telegram, WhatsApp Cloud or WeCom webhook spends starting fetches and stores for its attachments before it answers; Slack
gives up after 3 seconds. Once it passes, no further file is requested and no further store starts: a fetch in
progress is abandoned (a host that sends nothing is cut off too), and the transcript and model content carry one
note for each file left out, next to the oversize and skipped-files notes. A store that started before the deadline
runs to completion and its file is attached normally, with no note, because storage cannot interrupt a write a
worker thread has begun and cancelling the call would leave a file in the workspace that no message refers to. The
answer can therefore overrun the budget by one store, which is limited by the storage client's timeouts (the S3
client uses a 5 second connect and a 30 second read timeout per attempt; the local backend writes to disk). The
text and the files already stored are still accepted, and the receipt fingerprint still covers every original
attachment ID. Accepting the event (`accept_channel_event`, one database transaction) and the replay check before
the fetch run outside the budget.

Slack, Telegram and WhatsApp Cloud write each file body to an unlinked temporary file as it downloads and store it from
there once the download response is closed, so an attachment is never held in engine memory whole. The file is removed
when its store returns or fails, when the deadline stops the store from starting, and when the delivery is cancelled.

Slack, Telegram and WhatsApp Cloud also take a short in-flight claim before they fetch (Redis, keyed like the event receipt,
lasting the budget plus ten seconds, which covers the replay check and the acceptance transaction that run
outside the budget). A provider redelivery that arrives while the first delivery still holds the claim is
refused with a retryable `503`, a `Retry-After` header (the claim's lifetime) and `detail.code`
`channel_event_in_flight`, with no second download or storage write. It is never acknowledged with a 2xx,
because the provider reads that as delivered and the event would be lost if the first delivery then failed.
The first delivery releases the claim when it ends, however it ends, so the redelivery is answered by the
durable receipt (a replay, acknowledged) or, when the first delivery failed, processed in full. How each
provider redelivers:

- Slack redelivers a non-2xx or slow (over 3 seconds) event up to three times, about immediately, after
  about a minute and after about five, with `X-Slack-Retry-Num` 1 to 3
  ([Slack retry behavior](https://slack.dev/keep-the-lights-on-error-handling-for-slack-apps),
  [measured](https://slack.green/en/blog/slack-events-api-retry)). The third retry (`X-Slack-Retry-Num: 3`)
  ignores a held claim and proceeds, because nothing follows it; the receipt reservation still keeps the
  event from being accepted twice, at the cost of at most one repeated download.
- Telegram repeats a non-2xx webhook request and gives up after a reasonable number of attempts
  ([`setWebhook`](https://core.telegram.org/bots/api#setwebhook)).
- WhatsApp Cloud retries a non-200 with decreasing frequency for up to 7 days. A batch processes its other
  messages as before and then answers the whole delivery with the `503` when any message found its claim
  held; the messages already accepted replay on the redelivery.

A claim left by a dead process expires, and with Redis unavailable the webhook behaves as it did before. The
claim is advisory: the durable receipt stays the only dedupe, and a replay after acceptance still answers
through it.

A Slack event with neither `ts` nor `event_id` has no identity to claim or dedupe. Slack sends `event_id` on every
callback and `ts` on every message and app mention
([Events API](https://docs.slack.dev/apis/events-api), [`message`](https://docs.slack.dev/reference/events/message),
[`app_mention`](https://docs.slack.dev/reference/events/app_mention)), so such an event is refused with `400` and
`Slack event ID is required`, like a Discord or WeCom event without an ID, before any claim, download,
sender resolution or write.

A signed Slack event from a sender who is not a linked member (an unlinked or unbound account) is acknowledged with
`200` and `{"ok": true}` and ignored, as WhatsApp does: nothing is accepted or stored, and no reply is posted into Slack,
because a group channel would get one per message. The delivery's in-flight claim is released as for any delivery that
ends, so a redelivery is processed again rather than refused with `503`. Returning an error instead would only make
Slack redeliver the event three times.

A Feishu message event without a `message_id` has no identity to dedupe on. Feishu sends `message_id` on every
`im.message.receive_v1` event and names it the key to deduplicate repeated pushes
([Receive message](https://open.feishu.cn/document/server-docs/im-v1/message/events/receive)), so the webhook refuses
such an event with `400` and `Feishu message ID is required` before any download, sender resolution or write. Over
the WebSocket the same refusal would make the frame answer `500`, as lark-oapi's own `_handle_data_frame` does for any
handler error, and Feishu would redeliver an event that never gains an ID; it is logged as a warning and acknowledged
instead. A message kind the agent cannot read (sticker, audio, interactive card and the like) and every event type
other than `im.message.receive_v1` (bot added, message read, reactions) are acknowledged on both paths without loading
the agent or model. A message from a sender who is not a linked member is acknowledged and ignored on both paths, with
no reply and nothing written; Feishu holds no in-flight claim, so there is none to release. Every other refusal (a
revoked connector source, a conflicting event, a 403 from authorization) still fails the delivery.

A DingTalk stream message without a `msgId` has no identity to dedupe on: the event key would be the same for every
such message of a conversation, so the second would be answered as a replay or a conflict, and a media message would
be recorded in the intake under that shared key before acceptance refused it. The bot message payload carries the message ID as `msgId`
([Receive messages](https://open.dingtalk.com/document/dingstart/robot-receive-message)), so the stream logs a
warning and acknowledges a message without one before any replay check, intake record, download, store or acceptance. An error
acknowledgment would not help: DingTalk pushes bot messages once and uses the acknowledgment only for diagnosis
([Stream protocol FAQ](https://open-dingtalk.github.io/developerpedia/docs/learn/stream/protocol)). A message from a
sender who is not a linked member is acknowledged and ignored too, with no reply and nothing written. Every other
failure (a database, Redis, storage or provider error, a revoked connector source, a conflicting event, a 403 from
authorization) still answers the SDK with an error code.

A Google Chat message event without `message.name` has no identity to dedupe on. Chat names every message
`spaces/{space}/messages/{message}` and the receipt is keyed by project, space and that name, so the webhook refuses
such an event with `400` and `Google Chat message name is required` before any download, sender resolution or write.
No inline pipeline answers it. A message from a bot, or with neither text nor an attachment, is acknowledged
with `{}`, and an `ADDED_TO_SPACE` event without a message is answered with the welcome text; none of them is
accepted. A message with no sender, or from a sender who is not a linked member, is acknowledged with `{}` and
ignored: nothing is accepted or stored, and no reply is sent. Every other refusal (a `403` from authorization, a
`422` for media Chat cannot serve, a conflicting event) still fails the delivery. Google Chat holds no in-flight
claim.

A WeCom text, image, file or video callback without a `MsgId` has no identity to dedupe on and never gains one, so the
webhook refuses it with `400` and `WeCom message ID is required` before acceptance, sender resolution or any media
download; the `503` every other failure gets would make WeCom retry it. A KF sync page is read, not delivered, so one
message that cannot be accepted must not hold back the rest: a message without `msgid`, or an image, file or video
without `media_id`, is logged as a warning and skipped, and unsupported origins and kinds are skipped too. A message
from a sender who is not a linked member is acknowledged with `success` and ignored on the callback, inside a KF page
and over the AI Bot WebSocket, with no reply and nothing written; over the WebSocket the stream is finished with an
empty reply, as for an accepted message, and a message without an ID is logged and finished the same way. A WebSocket
text, image, file, mixed or video frame that names no sender is logged as a warning with the frame's keys and answered
with a fixed "unable to identify the sender" reply before any download, storage or acceptance. Every other
failure (access token, `sync_msg`, storage, database, a 403 from authorization, a conflicting event) still answers
`503` without saving a checkpoint. Receipts dedupe what was already accepted if WeCom calls again.

WeCom KF sends the callback token and saved cursor on every 20-message pull. The PostgreSQL
`wecom_kf_cursors` checkpoint is scoped to channel config, corp and customer-service account (empty for an
unscoped pull), expires after three days, and is removed on config deletion. A message that names no account belongs
to the account a scoped pull reads, so one message ID under two accounts keeps two receipts; a page carrying a message
of another account fails the pull before any of its messages is accepted and keeps the checkpoint. The idempotent table is installed
by rerunning the baseline; no backfill is needed. The callback saves the latest fully settled page with a
compare-and-set. If a peer wins the checkpoint or the callback runs out of time, it answers `200 success`.
`WECOM_KF_CALLBACK_BUDGET_SECONDS` (above 0 up to 4, default 3.5) starts at callback entry, limits each provider
pull, and leaves time to save the checkpoint. A clean budget stop logs `budget_stopped` and increments
`maraclaw_wecom_kf_budget_stopped_total`. A fetch for one message uses the smaller of the two budgets.
If another drain holds a KF media claim, this drain skips that message, continues with the others, and writes
no checkpoint. Durable acceptance and any storage write already started continue outside cancellation scopes.

A KF callback that leaves pages unread (its budget ran out, before the first page included, or a media claim was
held) or that fails records the account in `wecom_kf_backlog` before it answers. The row is keyed like the
checkpoint, needs no cursor and is removed with the config; this one write runs after the budget, like acceptance.
The worker role's `wecom_kf` recovery pass (`app/services/channels/wecom_kf_worker.py`) leases up to four due
accounts for 120 seconds and pulls each once without a sync token: at most 10 pages in 10 seconds, with the same
page validation, receipts, sender routing and media limits as the callback, and media fetches limited only by that
pass. A drained account is removed unless a notification arrived during the pass; an unfinished one is due again at
once, or after the claim's lifetime when another delivery held a message. WeCom's rate-limit answers (errcode 45009,
45011 or 45033, or HTTP 429) hold the account, and the rest of that corporation's accounts in the same pass, for 60
seconds or the longer `Retry-After` of a 429 (seconds or an HTTP date, at most three days). The wait is stored, so
neither a restarted worker nor a fresh notification shortens it. The pages settled before the refusal are saved first,
under the same held-claim and compare-and-set rules, so a provider that answers one tokenless page per interval still
moves the account forward. A page whose continuation leads back to a cursor
the same pull already read (A to B to A, or a last page that rewinds) fails the pull at once and keeps the
checkpoint. Other failures back off from 5 seconds, doubling up to 15 minutes. A backlog whose configuration no
longer serves it (deleted, not WeCom, unconfigured, another corporation, no secret, WebSocket mode) or
whose latest notification is older than the three days WeCom keeps history is dropped without a read. Database
errors end the pass and leave its leases to lapse.

WhatsApp validates the raw-body signature before processing, visits every message
in a batch, and returns a retryable failure when acceptance fails. Earlier committed
events replay safely when the provider redelivers the batch. A message without an `id`
can never gain one, so it is skipped with a warning before any claim, download, sender
resolution or write and never makes the delivery fail; the rest of the batch is processed
as before.

The WeChat poller stores its `get_updates_buf` cursor only after every message of a batch has been handled, and a
failed batch is fetched again from the same cursor after a capped backoff. A message without a `message_id` can
never gain one and a message from a sender who is not a linked member is refused on every redelivery, so either
would hold the poller on that batch forever. `process_wechat_message` logs a warning (no ID) or an info line (unlinked sender)
and skips the message before any context cache write, media download or acceptance, and the cursor moves past it.
Storage, database, Redis and provider HTTP failures still propagate: the batch is fetched again from the old cursor
and the receipts dedupe the messages already accepted.

A message whose media descriptor or key is permanently malformed (no CDN reference, an AES key that is not 16 bytes)
can never be fetched on any redelivery either, so it is rejected once instead of failing the batch: after the replay
check and the context write, `reject_wechat_message` stores one `wechat_message_rejections` row for the channel, the
login generation and the message (a reason code, never a token, URL, key or text), and the batch goes on. Nothing of
that message is fetched, accepted or queued, and it gets no receipt. A replayed batch (a crash after the row was stored
and before the cursor was) finds the row before it writes anything for that message and skips it like an accepted one:
no second row and no reply context, so the token of the rejected message cannot replace the newer one of a message that
followed it in the batch. A relink or a deletion that replaced the login drops the batch like any other write. A failed
download, a decryption failure, a quota refusal and a database error are never rejections: they keep the cursor.

Each WeChat account keeps its own poll loop and cursor, and every loop shares one HTTP client that is built on first use
on the running event loop (a client of another loop is dropped unclosed, never reused) and closed by `stop_all`, which lets go of
it before it awaits anything and again once its pollers stopped (`stop_client` leaves it open; it has no connection cap, because each account holds a long
poll open). A per-agent lifecycle lock serializes start, stop and reconcile decisions, so a reconcile pass during
a restart never starts a second poller. Each lifespan (`open()`) has its own locks, and a stop the runtime abandoned from an
earlier one never blocks or clears a later one (a health write it already had in flight can still land; the new poller
rewrites it on its next poll). A poll reads only its poll fields and opens only the bot token, so an empty poll
costs one narrow read and no write: connector health is written only when it changes, and the cursor, the session flag and the context cache are
merged into the JSON in place without touching `updated_at`. Every one of those writes is fenced on
`channel_configs.login_generation`, which each QR confirmation replaces, and deleting the channel removes the row
before the connector role stops its poller. A poll that was suspended across either gets `WeChatLoginChangedError`,
drops its page without accepting a message or backing off, and reads the row again, so a stale cursor, token, context
or health value never lands on the new login. A message that waited on its media across a relink is refused the same
way: its event carries the login generation, and acceptance, under the channel row lock, rejects another one.

All channel types read `login_generation`. For existing databases, run `uv run python -m app.scripts.bootstrap_db`
from `engine/` before starting upgraded services, or use the `bootstrap` or `all` role. Bootstrap adds the column
if missing. Existing WeChat logins use the empty generation until the next QR confirmation. No relink is required.

WhatsApp free-form replies require a signed inbound `metadata.phone_number_id`
matching the configured receiving phone number. Its Unix-second message timestamp,
account, and conversation are immutable receipt evidence committed with acceptance;
changed metadata conflicts on native-message replay. Missing, malformed, or
future-dated timestamps never open a reply window, including on later replay.
Immediately before each WhatsApp POST, including resumed or later chunks, the
transport selects the latest eligible provider timestamp for the exact current
configuration, phone account, agent, tenant, provider, and conversation. The allowed
interval is `provider_timestamp <= now < provider_timestamp + 24 hours`, not 24 hours
from engine receipt. Missing evidence and expiry persist respectively as
`whatsapp_window_unavailable` and `whatsapp_window_expired`; these terminal intents
are not retried or revived by subsequent inbound activity. New inbound activity can
only authorize a new reply turn. The `send_channel_message` tool supports text-only
WhatsApp follow-ups to an already bound, authorized contact in their exact existing
non-group reply session. The same receipt window applies, with a 4096-character
limit and no template sends. Provider acknowledgement means acceptance, not delivery;
timeouts and accepted-but-unrecorded history failures must not be automatically retried.
The receipt columns and terminal reasons require a fresh schema baseline; no
existing-database upgrade is supplied.

WeCom text webhook acknowledgments wait for acceptance. KF callbacks can leave a durable backlog as described above. DingTalk stream callbacks
await acceptance on the application loop before returning an SDK success acknowledgment;
an unavailable loop or failed acceptance returns an SDK error acknowledgment with a fixed message: the failure's own text
can carry identifiers, so neither the acknowledgment nor the log holds it, and the log line names the exception type.
For a media message the awaited work is
its intake record; the `dingtalk_intake` worker accepts it afterwards from that row. DingTalk does not re-push bot
messages after an error acknowledgment (only event-subscription topics are re-pushed), so a DingTalk message whose
acceptance (or, for media, intake record) fails is not delivered again. Feishu WebSocket
event frames likewise receive success only after acceptance, including multipart frames.
Provider retry policies and connection lifetime still bound redelivery; these acknowledgments
do not promise exactly-once external delivery.

Replies are produced by OpenClaw and returned through `/gateway/report`, not by a
second synchronous engine LLM turn. See [gateway report delivery](gateway-report-delivery.md)
for durable chunk checkpoints, provider backoff, and delivery ambiguity limits.

## The `/goal` command

A member starts, checks or pauses an agent goal by typing `/goal` in the web-e agent chat
or in a provider chat. `/goal <objective>` creates an ordinary task owned by the sender
and runs it as a task goal; the agent answers that it started and posts one more message
when the goal ends. The mechanism, the replies and the limits of the goal itself are in
[Chat goals](shared-openclaw-runtime.md#chat-goals).

### Grammar

`parse_goal_command` (`app/services/chat_goal_command.py`) is the only parser. It is pure
and case-insensitive, and it reads `/goal` at the start of the message after blanks and
after mentions of the bot: Teams `<at>name</at>`, text mentions such as `@bot` (WeCom,
DingTalk) and Feishu's `@_user_1`, and `<@id>` or `<@!id>` (Discord). A trailing
`@botname` on the command word (`/goal@MyBot`) is accepted. `/goalpost x` and
`please /goal x` are not commands.

- `/goal` or `/goal status`: status.
- `/goal pause`: pause. It stops the goal from continuing; a step already running may still finish.
- Anything else after `/goal` is a start: `/goal start <objective>` or `/goal <objective>`.
  `start` is the only keyword, so `/goal Create a report` and `/goal set up the digest`
  start goals whose whole text is the objective. `status` and `pause` count only as the
  exact word, so `/goal pause all emails` starts a goal, and `/goal start pause` is the
  unambiguous way to start one whose objective is `pause`. An objective that itself begins
  with the word `start` needs `/goal start start ...` (or another first word).

A multi-line objective is kept as typed. A start with no objective is answered with a
usage message, and an objective above 16,000 characters (`OBJECTIVE_MAX_CHARS`) with a
refusal that names the limit.

### Surfaces

- Web chat (`WS /ws/chat/{agent_id}`): a text message with no attachment and no inline
  image, in a web session (the member's canonical chat or a web group chat).
- Provider chats: a plain text event of any provider whose events are accepted through
  `accept_channel_event` (`channels/submissions.py`), in a direct message or a group. The
  sender must be a linked member with `manage` or `use` access, as for any message.

These stay ordinary turns, charged and queued like any message: WhatsApp Personal and
Zalo Personal (QR sources), any event with media or attachments (a captioned photo
included), events that are not plain text, such as a Discord slash command, and a message sent
from web-e into a provider or agent session (an organization admin can open both), whose
acknowledgement could not reach the web socket.

### What happens

A recognised command is consumed: no gateway turn is queued for it, and it is never
charged a conversation, workspace or daily-message quota.

Acceptance records the command and reply session in `chat_goal_operations`. A pause also records the sender's
current task IDs and execution tokens. The handler, a retry and the `chat_goal` worker compete for the same
operation. A worker can finish it without a live socket or another webhook. It reuses the saved answer, never
repeats an uncertain start, and posts the pause outcome separately under the `:pause` key.

- Web: `chat_submissions.accept_submission` parses the stored text after the replay lookup
  and the writable-session and expiry checks, reserves the submission like a turn and
  skips the charges and the enqueue. A start still runs the model and update-gate checks
  of a turn (`prepare_openclaw_message`) and discards the result, so a missing company
  model or an OpenClaw update window refuses it for the reasons a turn is refused;
  status and pause skip those checks. The user's message is stored as typed. After the
  commit the handler in `websocket.py` runs the command and answers with one assistant
  message, sent as one `done` frame whose `message_id`, `entry_id` and `turn_id` are all
  that message's own id. No `status` `thinking` frame is sent. A resent
  `client_submission_id` re-sends the stored ack and never creates a second task.
  If the handler fails, the socket gets a non-fatal `error` frame that tells
  the user to send `/goal status` before trying again, since the start may already have
  committed. Resending the same message can resume unfinished work;
  typing the command again is a new message that starts a second goal or gets the busy
  reply.
- Provider chats: `accept_channel_event` parses `event.text` untouched before anything
  changes, because the receipt fingerprint includes the text. The branch sits after
  sender authorization, the receipt reservation, the chat binding and the Personal early
  return, and before the quota charge; nothing is written to the web transcript. The
  handler runs after the acceptance transaction commits, on a replay too, keyed by `im:`
  and a SHA-256 of the config id, provider and event key. Its reply is a completed
  conversation-less gateway row (`routing_reason` `chat_reply`) with one `im` report
  intent pinned to the chat's reply session, which `gateway_report_relay` delivers like
  any report: for a direct message that is the provider chat, not the sender's canonical
  web session, and for a group it is the group session. A failing handler is logged by
  exception type and never fails the webhook. A redelivery can resume unfinished work
  but never selects new tasks for a pause. Slack and Feishu check
  `is_channel_event_replay` before accepting and return on a replay, so a redelivery never
  re-runs the handler there.

### Limits

- The goal sees only its objective, not the chat history.
- The chat shows the acknowledgement and one end notice; the goal's own first-run reply is
  not shown there.
- Notices are best effort. A WhatsApp Cloud chat takes free-form messages only inside the
  24-hour reply window described under Inbound Acceptance, so a notice that comes later
  is not delivered (`whatsapp_window_expired`).
- Nothing queues: at the plan's goal limit a start creates nothing and the reply says the
  agent is busy. There is no `/goal resume`; a paused task is run again from the Tasks
  page as a fresh run.
- A brand-new chat whose first message is a command is titled after the command text,
  `/goal ...`.

## Side questions: `/btw` and `/side`

A member asks the agent something about the chat, while the agent works or when it is idle,
by typing `/btw <question>` or `/side <question>` (the same command) in the web-e agent chat
or in a provider chat. One labelled answer follows: `Side question: ` with the question on one
line (cut at 200 characters), a blank line, then the answer. The agent's own conversation
keeps neither, so the running turn and later turns do not see them. The mechanism is in
[Chat side questions](shared-openclaw-runtime.md#chat-side-questions).

- Grammar: `parse_side_question` (`app/services/chat_side_command.py`) is the only parser. The
  command starts the message under the same rules as `/goal`; a colon may follow the word
  (`/btw: why?`) and case does not matter. `/btwx` and `please /btw x` are not commands.
- Surfaces are those of `/goal`. WhatsApp Personal, Zalo Personal, a message with a file and a
  message typed from web-e into a provider or agent session stay ordinary turns.
- In a group the answer goes to the group, where everyone can read it.
- A question is charged like a turn (conversation quota and the agent's daily message). The
  fixed replies cost nothing: no question after the command, a previous question still open,
  or nothing in the chat to ask about yet.
- A member has one open question per agent. A question has 300 seconds, the wait for a free
  slot included. It is asked once and never repeated by the engine: a timeout, a refusal or
  an engine restart is answered with a fixed text that says to ask again.
- From OpenClaw 2026.12.21 a chat can be too long for a side question. The answer then says to
  send the question as a normal message, because asking again would be refused too.
- The agent must run OpenClaw 2026.12.18 or newer. An older one answers that it needs an
  update first.
- web-e shows the question and its answer in the chat history. A provider chat's history has
  neither, like a `/goal` command, but the database keeps both texts, in
  `chat_side_questions` and `gateway_messages`, like those of an ordinary provider turn.
- The answer is text only: a file the agent names in it is not attached.
- Slack delivers a message that starts with `/` only for a registered slash command, so a
  member there writes the bot's mention first (`@bot /btw why?`).

## Personal QR WhatsApp connection recovery

The connector role runs one personal QR bridge (`connectors/whatsapp`) per linked
agent. Transient failures keep the encrypted credentials of a paired account and its
reply routes: a bridge `transport_failed` close after its own reconnects, a non-zero
bridge exit, a broken pipe, or a malformed bridge frame. Malformed frames count as
transient because they point at a bridge defect or version skew, not a revoked
account. So is a temporary database overload while the bridge reads the account's
stored keys (a lookup or a paged listing): an exhausted pool, a canceled statement or
a lock timeout. The bridge then closes with `auth_read_unavailable`, nothing is
deleted or rewritten, and the owner is not asked to pair again after a pool restart.
The connection shows `reconnecting` and restarts only after 5, 15, 30, 60 and
120 seconds for successive failures; claims check that retry time under the row lock.
The retry budget, kept credential-free in the channel's `extra_config.whatsapp_runtime`,
refills only after a restarted bridge keeps its link up for 120 seconds; opening a
socket alone does not. An exhausted budget pauses the connection with its credentials
kept, and the creator's start or relink clears the budget.

Pending replies survive a retry and are sent after the reconnect; pausing or
disconnecting cancels them. A reply that reaches the bridge while it is between
sockets is recorded as rejected and is never sent later. Unpaired attempts, logout,
a replaced or forbidden session, account conflicts, ambiguous identity, credential
store failures and lost owner authorization end the connection as before. Credential
store failures include a failed or unconfirmed key write, a key that cannot be
decrypted or decoded, and any database error that is not a temporary overload of a
read; a read outage that meets a disconnected owner or a replaced claim ends the same
way, and a late transient close never revives a connection that one of these already
ended.

## Personal bridge fleet limits (WhatsApp and Zalo)

Each connector process supervises its personal bridges with three settings per bridge, so a
worker restart with hundreds of linked numbers returns them in paced waves instead of
spawning hundreds of Node processes at once:

| Setting (`WHATSAPP_PERSONAL_` / `ZALO_PERSONAL_`) | Default | Range | Meaning |
|---|---|---|---|
| `MAX_RUNNING_CHILDREN` | 200 | 1-5000 | Live bridge leases across all engine processes (fleet-wide) |
| `MAX_STARTS_PER_POLL` | 5 | 1-100 | New bridges each engine process starts on each one-second supervisor poll |
| `WORKER_HEAP_MB` | 512 | 64-8192 | V8 old-generation ceiling in MiB of each bridge's SDK worker |

Waiting connections start longest waiting first: the later of when the previous bridge was
released and when its retry gate opened. A connection in cooldown or inside its durable
`retry_at` never counts against the pace, and neither does a claim that is declined (a stopped agent
or an owner who lost authorization): only a claim that wins a bridge counts, so a declined connection
never holds back the ones behind it. Once the ceiling is reached the supervisor logs
`fleet_ceiling_reached` once and keeps polling; each freed slot goes to the next waiting connection.
The candidate read is one joined query, whatever the number of connections.

The ceiling is fleet-wide and per bridge, so replicas share it instead of multiplying it. Every claim
takes a transaction-scoped advisory lock (key `personal_bridge_fleet:whatsapp` or
`personal_bridge_fleet:zalo`, hashed with `hashtextextended`) and counts the connections whose lease is
live (`claim_token` set and `lease_until` in the future); at the ceiling it is refused, the process stops
claiming for that poll, and `fleet_ceiling_reached` logs once per episode with the fleet-wide count. A bridge
renews its 30-second lease about every second, so a process that died stops counting after at most 30
seconds (its row stays claimed until teardown, as before). An idle bridge costs one owner check, one lease renewal and one
lock-free probe of the pending-send indexes each second (Zalo probes text and media separately); only a probe that finds a
pending send, or a dispatched send still waiting for its result, leads to dispatch authorization, a media job or the
uncertain-send sweep, so unlinking or stopping an idle bridge still ends it within about a second. A connection row locked elsewhere (the creator's
start, a revoke, another claimer) is declined without waiting. Each claim is abandoned after 10 seconds and
handled like a failed one (the per-connection cooldown); because a hung claim usually has a shared cause
(a stuck lock holder or the database), the timeout also ends that poll's claims, so one poll spends at most
one 10-second budget however many connections wait, the pass still beats, and the next poll starts with the
connections behind it. Any other claim error only skips its connection. Every
replica enforces its own configured ceiling against the shared count, so set the same value on all of them.

The parent passes the heap ceiling as `--worker-heap-mb=<MiB>` after the bridge entry; the
environment still carries only `PATH`. A worker that outgrows it ends only its own bridge, which
reaches the parent as an ordinary transient child death: WhatsApp exits non-zero after a
`worker_exit` failure diagnostic and Zalo closes with `transport_failed`. The durable retry budget
(5, 15, 30, 60, 120 seconds) is charged, no replacement starts before its `retry_at`, and
paired credentials are kept even once the budget is spent.

## Personal QR WhatsApp bursts

Personal QR self-chat text uses durable burst collection. Cloud API WhatsApp and
other channels retain their existing per-message admission behavior.

Each accepted original commits its own native receipt, transcript entry, and quota
charge. Replays do not extend collection, charge quota again, or add another member.
The engine reserves one pending gateway turn for a contiguous, same-scope burst and
joins its original texts with two newlines. It becomes ready after two seconds of
quiet, with a maximum collection window of five seconds from the first member.
Five seconds is not an execution deadline: an earlier active or uncertain turn in
the same human lane, unavailable model, or guest update gate can still delay
execution.

There is one active turn per human lane (one lane per agent and user). Committed
immediate wakes and pending recovery claim the actual FIFO head through
`openclaw_shared_dispatch`;
they cannot skip an unready head. A claimed turn's body and model selection are frozen. New
arrivals form a later turn, and an intervening web entry or different sender/route
prevents appending to an earlier burst. Admission does not rewrite guest model
configuration; dispatch applies the selected model under guest-write exclusion
before committing the claim. Uncertain deliveries are not timeout-requeued.

The worker/all role owns the required `openclaw_dispatch_reconciler` loop. It scans
pending lane heads in keyset pages of 50 at a one-second interval and uses the normal
owned wake admission; delivered work is not replayed.
Missed in-process wakes and process restarts therefore do not erase pending bursts.
Disconnect, ownership changes, or stale route fences cancel unclaimed bursts while
retaining accepted transcript entries and their quota charges; they do not redirect
old work to a newly linked account.

| Environment variable | Default | Meaning |
|---|---:|---|
| `WHATSAPP_PERSONAL_BURST_QUIET_SECONDS` | 2 | Quiet interval before a burst is ready |
| `WHATSAPP_PERSONAL_BURST_MAX_SECONDS` | 5 | Maximum collection window |
| `WHATSAPP_PERSONAL_BURST_PENDING_COUNT` | 50 | Pending accepted Personal originals per human lane |
| `WHATSAPP_PERSONAL_BURST_PENDING_BYTES` | 65536 | Pending original UTF-8 bytes, excluding separators |
| `WHATSAPP_PERSONAL_BURST_BODY_BYTES` | 16384 | One joined turn's UTF-8 bytes, including separators |
| `WHATSAPP_PERSONAL_BUSY_NOTICE_COOLDOWN_SECONDS` | 30 | Minimum interval between notices for the same frozen scope |

The pending caps exclude the one in-flight turn, which is separately bounded by
the body limit. Capacity is checked before quota. Capacity, body-size, and quota
rejections are durable native-event outcomes: they retain no rejected body and
create no user transcript, guest work, or quota charge. A replay remains rejected;
the user must send a new message after the condition clears. A cooldown-controlled
notice explicitly says the message was not queued and asks the user to resend.
Notices use the existing durable reply journal without a model invocation or chat
history entry. They can appear in the access-checked gateway operational listing.
Pending limits and notice cooldown are not global storage or ingress-rate limits.

Persistence requires `personal_burst_batches`, `personal_burst_inputs`, and
`personal_busy_notices` from `scripts/schema_baseline.sql`. These definitions are
fresh-schema initialization, not an automatic existing-database upgrade. No live
migration is supplied or performed by this feature.

## Canonical types

Stored on `channel_configs.channel_type` (`channel_type_enum`):

| Type | Product | Transport | Module entry |
|------|---------|-----------|--------------|
| `feishu` | Feishu / Lark | stream + event webhook | `api/feishu.py` + `feishu_ws.py` (durable native-event submissions via `feishu_submissions`) |
| `wecom` | WeCom | stream | `api/wecom.py`, `services/wecom_stream.py` |
| `dingtalk` | DingTalk | stream | `api/dingtalk.py`, `services/dingtalk_stream.py` |
| `slack` | Slack | Events API webhook | `api/slack.py` (durable native-event submissions) |
| `discord` | Discord | gateway | `api/discord_bot.py`, `services/discord_gateway.py` |
| `microsoft_teams` | Microsoft Teams | Bot Framework webhook | `api/teams.py` (durable native-event submissions) |
| `google_chat` | Google Chat | Chat app HTTP endpoint | `api/google_chat.py` (full shared package) |
| `wechat` | WeChat | poll / ilink | `api/wechat.py`, `services/wechat_channel.py` |
| `whatsapp` | WhatsApp | Cloud webhook / Personal QR connector | `api/whatsapp.py`, `channels/whatsapp_personal_supervisor.py` (proactive not registered) |
| `telegram` | Telegram bot | Bot API webhook | `api/telegram.py`, `channels/telegram.py` |
| `zalo_personal` | Zalo personal | QR login / live listener | `api/zalo_personal.py`, `channels/zalo_personal_supervisor.py` |
| `zalo_bot` | Zalo Bot Platform | HTTPS webhook | `api/zalo_bot.py`, [SDK evaluation and setup](zalo-bot.md) |
| `atlassian` | Atlassian tools | not chat inbound | `api/atlassian.py` |

Aliases (`teams` → `microsoft_teams`, `gchat` → `google_chat`, …) live in
`app/services/channels/types.py`.

## Telegram bot and Zalo personal

These channels accept private text messages and return the agent's reply through the
durable outbound pipeline. Zalo also supports the bounded file and media flow described
below. Groups and proactive tool sends are not enabled. A connected provider account does not grant its contacts access to an
agent: each sender must link an active MaraClaw membership with access to that agent.
Use the member Channels tab to issue a temporary linking code, send the displayed
command to the bot or linked personal account, and check the resulting link status.

For Telegram, the agent creator saves only a BotFather `bot_token` in the Channels
tab (`POST /api/agents/{agent_id}/telegram-channel`). The engine generates a
cryptographic, Telegram-compatible webhook secret and automatically calls Bot API
`setWebhook` with the engine's public HTTPS webhook URL, `secret_token`, and
`allowed_updates=["message"]`. Configure deployment-owned `PUBLIC_BASE_URL` to a
public HTTPS address on a Telegram-supported port (443, 80, 88, or 8443); request
Host headers never supply that address. An unusable address returns 503 before any
registration or write. A Telegram rejection, malformed acknowledgment, or transport
failure returns a safe 502 without saving the new credentials.

The bot token and webhook secret are encrypted at rest and masked in configuration
responses. `secret_token` is not accepted as public input. Later saves (including
an empty request for an existing configuration or a bot-token replacement) register
again with the existing valid secret and configuration URL. Existing manually
configured secrets remain valid. Unreadable credentials require a replacement bot
token; repair preserves an independently readable, valid secret, or generates a new
one when the secret is damaged. Telegram supplies the secret in
`X-Telegram-Bot-Api-Secret-Token`; the engine checks it before parsing the request.
Setup and deletion share a per-agent file lock in the engine's existing lock
directory, with a separate Telegram name, so overlapping repairs reuse the first
completed secret. Registration runs outside DB transactions and precedes the
encrypted configuration write. Telegram and PostgreSQL cannot commit atomically: if registration succeeds
but the write fails, save again to complete setup. Keep bot tokens out of command
history and HTTP debug logs. The provider adapter sends replies with `sendMessage`
and requires a message acknowledgment.

For Zalo Personal, the agent creator starts login at
`POST /api/agents/{agent_id}/zalo_personal-channel/start` and scans the displayed QR
image in the Zalo mobile app. The image expires and stays out of browser storage
and query caches. The member linking path is `/api/agents/{agent_id}/channel-links/zalo_personal`.
The connector stores the completed login credentials encrypted on the server and
restores them after restart. Transient transport failures preserve the encrypted session
and retry after 5, 15, 30, 60 and 120 seconds, releasing the claim only after the old
child is reaped. A successful heartbeat resets the retry budget. A bridge that fills its
10000-command ledger asks to drain instead of failing: the connector stops handing it replies,
lets the ones in flight finish (a file for up to 270 seconds), asks it to close and
starts a successor under the usual fleet and lease checks. That rotation keeps the session
and the owner's intent and costs no retry; a bridge that dies, cannot finish draining, or does
not exit with status 0 within 3 seconds after it closed is a normal transport failure, and a
reply that was mid-send stays uncertain and is never sent again. A command that still reaches
a full ledger is refused as rejected without closing the connection. Exhausted retries or
a replaced Zalo Web session pause recovery; the creator can reconnect with the stored
session or explicitly relink with a new QR code. Invalid stored credentials require
relinking. Disconnect revokes the session and its reply routes; old pending replies
cannot target a new account. The creator's status panel shows sanitized connection,
heartbeat, activity and retry timestamps. The connector role must be running, and the bridge must be built:

```sh
npm ci --prefix connectors/zalo_personal
npm test --prefix connectors/zalo_personal
```

The bridge pins the unofficial personal-account SDK `zca-js` to 2.4.0. It is separate
from the Zalo Official Account API. Its listener has no offline replay guarantee, and
another Zalo Web session may interrupt it. Provider acknowledgment is not proof of
recipient delivery; ambiguous sends are not automatically retried. See
[`connectors/zalo_personal/README.md`](../connectors/zalo_personal/README.md) for the subprocess protocol.

Every login, whether a new QR link or a reconnect with the stored session, loads Zalo
Web to detect the current API type and version, so the connector role needs outbound
HTTPS to `chat.zalo.me` and the `zalo-chat-static.*` host that serves its scripts. If
detection fails the SDK uses its built-in values and login continues.

### Zalo session maintenance and files

`ZALO_PERSONAL_KEEPALIVE_INTERVAL_SECONDS` selects a 60–1800 second cadence (default
300). Only one keepalive runs at a time. Changed cookies are encrypted and committed
before the bridge receives the persistence acknowledgment and resumes new provider
operations. A stuck keepalive or three settled failures ends the child and lets the
parent apply its bounded recovery policy. Existing uncertain sends are never retried.

`ZALO_PERSONAL_TYPING_ENABLED=false` is the default. Enabling it sends rate-limited
typing pulses only to currently bound, authorized private peers with recent active
reply work. Completion, cancellation, unlinking or loss of the connector lease ends
future pulses. The SDK has no explicit stop-typing operation.

Incoming media requires `ZALO_PERSONAL_MEDIA_ALLOWED_HOSTS`, a JSON list of at most
32 exact lowercase DNS hostnames verified for the deployment's provider media traffic.
The default empty list disables inbound attachment downloads. URLs, wildcards and IP
literals are not configuration values. Every HTTPS hop and resolved address is checked;
private destinations are refused, and cookies are selected for the full destination
URL. An offered link never grants permission to download from an arbitrary host.

The bridge recognizes current-message attachments with a supported top-level original
`href`; quoted files, thumbnails alone and unknown provider payload variants are not
treated as originals. No live-provider fixture is implied by the SDK's generic content
type. A linked sender is authorized before fetching bytes and again before accepting
the message. Limits are 10 MiB for images and 50 MiB for other files, with a 50 MiB
per-event budget. Transfers use bounded private bridge frames, not public download
links. Accepted bytes and their SHA-256 descriptor are stored, added to the transcript,
and materialized in the agent's mounted `workspace/uploads/zalo` directory, including
when managed storage uses S3. The native agent receives a real guest-readable path;
image interpretation still depends on the agent's available tools.

An agent returns a workspace or media file with a standalone `MEDIA:` path. Normal
native completion also recovers file markers from the exact completed run. The relay
snapshots the contained source before committing a version 2 reply plan, then sends
each file through the private attachment journal. JPEG, PNG and WebP use image metadata;
documents, audio and video can be sent as ordinary files. GIF output is not supported
by this buffer-based path. Missing, changed or uncontained sources fail explicitly.
Attachment-only SDK replies may have `message: null`; a valid attachment acknowledgment
is required. Accepted means provider acceptance, not recipient delivery. Version 1
text plans remain readable, and Zalo text chunks prefer newline or word boundaries
while preserving content and the 2000-code-point limit.

### Upgrade existing Zalo connectors

Take a database backup and stop all older engine processes before running bootstrap.
It renames existing `zalo` and `zalo-bot` enum values in place to `zalo_personal`
and `zalo_bot`, and updates the matching sender/link and session provider names.
Encrypted credentials, links, receipts and pending replies stay usable; no QR
relink is required just for the rename. Restart only the upgraded engine and
updated clients together. `start-from-docker.sh` with the default `all` role runs
bootstrap; deployments with separate roles must run the `bootstrap` role first.
Databases that never had Bot Platform support can opt in using the [Bot setup guide](zalo-bot.md).

## Fresh Installation

1. Initialize a fresh database with the schema baseline:

   ```bash
   uv run python -m app.scripts.bootstrap_db
   ```

   Bootstrap initializes fresh databases and applies only explicitly supported
   upgrades, such as the [Zalo connector rename](#upgrade-existing-zalo-connectors).
   Other baseline changes do not migrate deployed schemas.

2. Use the `bootstrap` or `all` process role for initial bootstrap, not API/worker/connector roles.
3. Public HTTPS base URL must be correct (`platform_service.get_public_base_url`) so
   webhook-url helpers return reachable endpoints.

## Google Chat setup

1. Create a Google Cloud project and **Google Chat app** (HTTP endpoint).
2. Note the **project number** (JWT audience for request verification).
3. Optional for reliable replies and proactive send: create a **service account** with
   Chat bot capability and download the JSON key.
   Scope used by MaraClaw: `https://www.googleapis.com/auth/chat.bot`.
4. Configure the agent (secrets are **write-only**; GET returns redacted metadata):

   `POST /api/agents/{agent_id}/google-chat-channel`

   ```json
   {
     "project_number": "123456789012",
     "service_account_json": {
       "type": "service_account",
       "client_email": "...",
       "private_key": "-----BEGIN PRIVATE KEY-----\n...\n-----END PRIVATE KEY-----\n",
       "token_uri": "https://oauth2.googleapis.com/token"
     }
   }
   ```

   - SA PEM is stored only in `extra_config.service_account_json` (never in
     `encrypt_key`, which is `VARCHAR(255)`).
   - `token_uri` other than `https://oauth2.googleapis.com/token` is rejected (SSRF guard).

5. Webhook URL (auth required):

   `GET /api/agents/{agent_id}/google-chat-channel/webhook-url`

6. Point the Chat app HTTP endpoint at that URL.

### Inbound behaviour

- Bearer JWT verified with Chat system certs; **issuer must be**
  `chat@system.gserviceaccount.com`; audience = project number.
- Text messages with a native message name commit durable acceptance before the
  webhook returns `{}`. OpenClaw executes the turn later; the report relay sends
  the reply through Chat API, using a service account. Missing delivery credentials
  remain retryable after repair; there is no synchronous LLM completion guarantee.
- Native-event receipts, not process-local or Redis hints, prevent duplicate
  acceptance across workers. Authorization is checked again on redelivery.
- Attachments are downloaded with the service account (`chat.bot` scope) before acceptance; without
  `service_account_json`, or for a Drive file, the delivery is refused with `422`.

### Proactive send

- Tool: `send_channel_message` with `channel=google_chat` (or auto-detect).
- Requires prior inbound traffic so a session holds `google_chat_spaces/...`.
- Resolves DM sessions for the member first, then agent-scoped sessions including
  **group** rooms (creator-owned group sessions are included).
- A member whose organization record is not linked to a MaraClaw account has no session, so the send is
  refused with "requires them to message the bot first"; nothing creates an account for them.

## Provider access tokens

Google Chat and Microsoft Teams outbound calls and Google Chat media downloads use the same Redis-backed
IM token cache as Feishu, WeCom and DingTalk (`app/services/im_token_cache.py`):

- A burst of replies costs one token exchange per account per expiry window across all workers, not one per
  message. Entries live for the provider's reported `expires_in` less five minutes.
- Google Chat entries are keyed by the service-account email, a SHA-256 digest of its private key and the
  scopes; Teams entries by app id, tenant and a SHA-256 digest of the client secret (managed identity has no
  secret). A rotated key or secret therefore never reuses an old token, and no key or secret is stored in Redis
  or logged.
- When Google Chat or Teams answers `401`, the rejected token is dropped (only if it is still the cached one)
  and the call is retried once with a fresh token. Google Chat keeps the same `requestId`, so a message that
  was already delivered is not duplicated. A media download that is still denied reports its usual `422`.
- A refused exchange is never cached and Redis errors fall open to a direct exchange.

## Security notes

- Channel GET endpoints for Slack/Google Chat require **creator** and return
  **redacted** secrets (`***` / metadata only).
- Prefer service accounts scoped only to Chat bot; do not reuse org-admin keys.

## Outbound tool routing

`send_channel_message` dispatches through a registry in
`agent_tool_exec/channel_messaging.py` using `channels.types.outbound_provider_key`.

## Related but different

| Surface | Purpose |
|---------|---------|
| Google Chat **channel** (this doc) | Bot HTTP app on MaraClaw |
| `google_workspace` SSO | Login/identity binding, not Chat messaging; provider directory sync is retired |
| gogcli `gog chat` CLI | User OAuth CLI inside agent workspace |
