# chat/ - transport, submissions and transcript reconciliation

Scope: socket attempts, wire validation, submission identity, history merging, transcript layout/windowing, skill-mention submission and rejected-turn recovery.

## Files

- `attachment-submission.ts`: `createAttachmentSubmission`, immutable upload-to-submission conversion.
- `history.ts`: `ChatHistory`, `joinHistoryRanges`, `refreshHistory`, `prependHistory`; chronological merge of cursor-paged history by entry identity.
- `live-stream.ts`: live reply correlation by gateway `turn_id`, monotonic `seq`, `base_seq` continuity (an append that extends a preview this tab never held latches the turn: it and every later append are refused until a replacement newer than anything seen, and updates at or below the newest `seq` seen are ignored; only a replacement with a newer `seq` and no `base_seq` lifts the pause, and a chunk naming no turn is not appended to it; a refusal binds no turn and is not activity for `chunk()`, which returns false; a chunk without `base_seq` is followed only while consecutive from `seq` 0), replacement snapshots and the last 64 completed turns. `done.message_id` remains the assistant entry identifier; a foreign completion must not clear another active stream or a pause that never bound a turn. The store accepts chunks synchronously (`chunk()` reports whether the active turn advanced; `latest()` is the accepted state that `done` and history decisions read) and publishes `getSnapshot()` at most once per animation frame through an injectable `FrameScheduler` (default `requestAnimationFrame`); `clear` and `reset` publish at once and invalidate the pending frame.
- `message.ts`: `ChatAttachment`, `ChatMessage`, `getChatMessageText`; message shape and attachment-aware display text.
- `protocol.ts`: outbound types, `inboundSchema`, inbound/receipt types and `isTurnAccepted`/`isTurnRejected` guards.
- `sessions.ts`: `isWritableSession`, `isOwnConversation`; chat writability and canonical own-session detection.
- `side-question.ts`: `isSideQuestion`, `isSideQuestionRow`, `openSideQuestions`, `applySideQuestionFrame`; `/btw` and `/side` rows, unanswered ones and their `done` frames.
- `skill-mentions.ts`: `resolveSkillMentionSegments`, `findSkillMention`, `filterSkillMentions`, `insertSkillMention`, `buildSkillMentionContent`; installed-skill mention parsing and submission content.
- `submissions.ts`: `createChatSubmissions`, `ChatSubmissions`; frozen envelopes, pending/accepted tracking and canonical session identity.
- `transcript.ts`: `ChatLine`, `acceptSubmission`, `mergeServerHistory`, `appendCompletion`; optimistic/history reconciliation.
- `transcript-window.ts`: `transcriptEntryId`, `transcriptLayout`, `firstVisibleRow`, `transcriptWindow`, `anchoredScrollTop`; stable row identity, measured-height layout, viewport selection and anchor restoration.
- `turn-rejection.ts`: `recoverRejectedTurn`, `restoreComposerDraft`; rejected-row state, recovery notices and draft restoration.
- `ws-client.ts`: `connectAgentChat`, `ChatSocket`, `ChatTransport`, `ChatConnectionState`; socket lifecycle, liveness, offline/suspended handling and protocol guard/type re-exports.

## Invariants

- Default ticket chain starts in `AgentChatPage` (`src/pages/app/agent-chat.tsx`):
  `connectAgentChat` -> internal `open` -> `issueChatTicket` (`src/lib/auth-api.ts`) -> `apiRequest` (`src/lib/http.ts`).
  The HTTP POST is `/api/auth/chat-ticket`; body carries `agent_id` and the known submission `session_id` when present.
  Issuance receives the captured owner and abort signal; response requires nonempty `ticket` and `session_id`.
  Resolve the ledger to the returned session ID before building `URLSearchParams` with `ticket`, `session_id`, `lang` and `heartbeat=1`.
  Pass `/ws/chat/${agentId}?${params.toString()}` to `transport.url`, then `transport.connect`.
  `handlers.issueTicket` can replace the default issuer; the socket module does not implement the HTTP mint itself.
- Close codes 4001/4003 stop retries and call `onClose`; only 4001 calls `store.expire(owner)`.
  Issuance `ApiError` 401/403 maps to those codes; other issuance failures map to 1011.
  Other closes back off with the capped delay `Math.min(8000, 600 * 2 ** attempt)` scaled by `0.5 + 0.5 * random()`; `handlers.random` injects the random source (default `Math.random`; tests pass a constant).
  Only the `connected` event resets the attempt counter, never the socket opening: a server that accepts and then closes before the handshake completes keeps backing off.
  `onReconnect` runs on successful openings after the first, not on the initial open. The engine closes local sockets with 1012 after a Redis resubscribe, which takes this reconnect path and refetches history; there is no resync event. 1012 and 1013 (the engine's eviction and connect-failure close) and 4029 (the user holds more chat sockets than `CHAT_SOCKETS_PER_USER`; `agent-chat.tsx` toasts a specific message) mean server-side pressure or a cap: the reconnect waits full jitter between 1 s and a ceiling of 5 s doubling to 30 s per consecutive attempt (`PRESSURE_*` in `ws-client.ts`, drawn from the injectable `random`) instead of the 300-600 ms first backoff, so a crowd closed together returns spread out; every other code keeps the ordinary backoff, and `connected` resets both.
- Liveness: heartbeat frames count as life and never reach `onEvent`. After `connected`, a socket with no frame for 25 s is discarded and reconnects through the backoff without waiting for `onclose`. The decision comes from the last-frame time, not from timer counts; a timer that fires more than 1 s late (throttled or sleeping tab) gets one 1 s re-check first.
- `CONNECT_DEADLINE_MS` (15 s, capped to what is left of the retry window) bounds each attempt: one that has not received `connected` (a hung ticket request or a silent socket) is discarded and goes through the same backoff. `connected` clears it.
- Retries stop after 120 s of continuous failure, counted from the last healthy moment or the last resume, and each backoff delay is capped to what is left of that window. The state becomes `suspended`: no timers and no ticket requests; the subscription, ledger and queued onboarding triggers are kept. `online`, a visible tab, `send` (when suspended) and `retry()` resume it, and the first two also cut a pending backoff short; pending work is resent once on the next open and `onReconnect` behaves as before. While offline no ticket is requested and the attempt, socket and timers are dropped.
- `onConnectionState` reports `connecting` (first attempt only), `connected`, `reconnecting`, `offline` or `suspended`, on change only. `now`, `schedule`, `online` and `visible` are injectable. 4001 and 4003 behave as above.
- A side question (`/btw`, alias `/side`, web chats only) runs beside the main turn. `isSideQuestion` mirrors the engine's parser; change both together. A row is a side row when it has `side_question_id`, or is a user row without attachments or `[image_data:` that parses as one. Everything that reads the main turn from rows skips side rows: the history tail, the quiet timer, `currentTurn`/`accepted` and the pending checks. A side line may be sent while busy, and its send, retry, acceptance, rejection and `done` frames leave busy, the preview, thinking, slow and info alone. Its echo is the user `done` whose `turn_id` equals `message_id`; its answer is the only assistant `done` with a `client_submission_id`. The event schemas carry nothing extra. While a side question has no answer row, its question shows a waiting line and history keeps being polled.
- `agent-chat.tsx` releases a live turn whose `done` was lost only when the main turn's authoritative history ends with an assistant row, none of its rows is pending, its last user/assistant line is an assistant, and no applied chunk has arrived for 15 s. It calls `liveStore.clear(turnId)` with that turn's id, so later stragglers from it are ignored. A shared or trigger turn that keeps streaming refreshes the quiet clock and is never released; dropping the `turnId === null` guard in the history effect would end such turns early.
- Parse inbound JSON with `inboundSchema.safeParse`; invalid JSON/schema emits `Malformed chat event` as an error event.
  Reserved acceptance/rejection types cannot fall through the generic event schema.
  Acceptance requires UUID submission/message/session IDs; submission rejection requires a UUID submission ID.
  ID-less onboarding rejections exclude invalid-submission, submission-conflict and invalid-attachment reasons.
- Submission matching uses owner object identity, agent ID, and original or canonical session ID.
  Retain the first frozen envelope per submission ID; accepted IDs cannot be submitted again.
  Acceptance requires a known envelope and the canonical session; history reconciliation needs user/submission/message IDs.
  On open, resend ledger-pending submissions before queued onboarding triggers; owner retirement retires the ledger and closes.
- Attachment submissions generate a UUID, use extracted text or `[Uploaded ${filename}]`, and retain workspace path/name.
  Without prose, `display_content` and `file_name` hold the filename. With resolved composer prose, `content` is the prose content, a blank line, then that text, and `display_content` is the prose display text; `file_name` keeps the filename. Freeze both attachment records and their array.
  `getChatMessageText` strips a matching user `[file:name]\n` prefix and hides filename-only attachment text.
- Paged history ranges are chronological. `joinHistoryRanges(earlier, later)` keys rows by `entry_id` and prefers the newer range's row on overlap, never merging on a shared parent `message_id`, because a parent's projected siblings can span two pages.
  `refreshHistory` joins the latest window onto the retained items and keeps the retained cursor; `prependHistory` takes the older page's cursor and `has_more` and joins it ahead of the retained items.
- Transcript merging matches user rows by submission/message ID, not text; deduplicate authoritative rows by `entry_id`.
  Preserve order: older local rows, authoritative history, unmatched pending users, remaining live rows.
  Completion deduplication respects entry IDs and already-authoritative parent message IDs.
- Transcript layout uses measured heights with an 88 px estimate until measured. Entry identity prefers `entry_id`, then `client_submission_id`, then `message_id`, with a WeakMap ID for otherwise anonymous local rows. Windowing adds eight rows before and after the visible range, unions caller-supplied pinned IDs and returns index order. `useChatScroll` owns measurements and the pending/rejected/focused pin set; rendering belongs to `components/chat/transcript.tsx`.
- A mention must start the message or follow whitespace; only names matching an installed skill resolve, and a trailing `.` run is tolerated. The picker and chips share `resolveSkillMentionSegments`, so display and submission cannot disagree.
  `buildSkillMentionContent` trims the draft. With no resolved skill, `content` is just that text; otherwise `content` lists each distinct skill's exact workspace-relative path ahead of the request and `display_content` keeps the user's text.
- Recover only a matching pending, not-accepted user row; an ID-less rejection produces an onboarding notice without editing rows.
  Invalid submission IDs, submission conflicts, invalid attachments and `message_too_long`/`file_name_too_long` disable retry (a retry replays the frozen envelope); `rate_limited` permits it; other rejection reasons permit it.
  Restore composer text before message content; `restoreComposerDraft` prepends recovered text with a blank-line separator.
- `isWritableSession` is true only when the engine reports `SessionOut.writable`. `isOwnConversation` matches the caller's canonical row: their `user_id`, `source_channel === 'web'`, `is_primary`, not `is_group`, and writable.

## Gotchas

- `close()` aborts issuance, clears socket queues, the retry, liveness and connect-deadline timers, and unsubscribes from the session store and the online and visibility signals; it does not retire a supplied submission ledger.
- Ledger rejection removes pending status but retains the original envelope; retrying that ID reuses its original payload.
- Without a completion message ID, only an identical final ID-less role/content pair suppresses an append.
