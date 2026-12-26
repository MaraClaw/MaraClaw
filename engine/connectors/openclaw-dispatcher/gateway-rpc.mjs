import { randomUUID } from "node:crypto";
import { readFileSync } from "node:fs";

const requiredScopes = ["operator.read", "operator.write", "operator.admin"];
const goalCapability = "session-goal-start-v1";
const request = JSON.parse(readFileSync(process.argv[2], "utf8"));
const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
// Without a correlatable messageId the caller cannot attribute any outcome, so only this case still throws.
if (request === null || typeof request !== "object" || typeof request.messageId !== "string" || !uuid.test(request.messageId)) {
  throw new Error("invalid request");
}

// Failures before any socket is opened are conclusive: nothing was submitted, so the caller may retry.
function notAdmitted(code) {
  return { version: 1, messageId: request.messageId, kind: "not_admitted", admission: "not_submitted", code };
}

// A pause answers with its own line, which carries neither timing nor admission: only what became of the goal.
function goalControl(result, status, code) {
  return { version: 1, kind: "goal_control", messageId: request.messageId, result, status, code };
}

// A side question answers with its own line too. `text` is the answer or, on a failure, the gateway's own words for a log.
function sideAnswer(result, text, code) {
  return { version: 1, kind: "side_answer", messageId: request.messageId, result, text, code };
}

const pause = request.op === "goal_pause";
// `side_question` runs OpenClaw's /btw beside the session's turns. It carries `question` instead of `message`, so an
// adapter that does not know the operation refuses the request and never runs it as a turn.
const side = request.op === "side_question";

// Null for a turn, which reports an admission instead.
function controlFailed(code) {
  if (pause) return goalControl("failed", null, code);
  return side ? sideAnswer("failed", "", code) : null;
}

// A turn that failed before any socket was opened was not admitted; a pause or a side question failed. All are conclusive.
function refused(code) {
  return controlFailed(code) ?? notAdmitted(code);
}

let early = null;
let token = "";
// A pause carries no message, timeout or model, so it is validated on its own.
const invalidPause = request.version !== 1 || typeof request.sessionKey !== "string" || !request.sessionKey ||
  typeof request.note !== "string";
const invalidSide = request.version !== 1 || typeof request.sessionKey !== "string" || !request.sessionKey ||
  typeof request.question !== "string" || !request.question ||
  !Number.isInteger(request.timeoutSeconds) || request.timeoutSeconds <= 0;
const invalidTurn = (request.version !== 1 && request.version !== 2) || (request.version === 2 && typeof request.stream !== "boolean") || typeof request.sessionKey !== "string" ||
    !request.sessionKey || typeof request.message !== "string" || !request.message ||
    !Number.isInteger(request.timeoutSeconds) || request.timeoutSeconds <= 0 ||
    !(request.modelRef === null || (typeof request.modelRef === "string" && /^[^/]+\/.+/.test(request.modelRef))) ||
    (request.extraSystemPrompt !== undefined && (typeof request.extraSystemPrompt !== "string" || !request.extraSystemPrompt)) ||
    (request.reportGateway !== undefined && typeof request.reportGateway !== "boolean") ||
    (request.attempt !== undefined && !(Number.isInteger(request.attempt) && request.attempt >= 1 && request.attempt <= 3)) ||
    (request.goal !== undefined && typeof request.goal !== "boolean") ||
    // The gateway refuses the identity prompt on a goal start, so a caller that sends both is wrong.
    (request.goal === true && request.extraSystemPrompt !== undefined);
if (pause ? invalidPause : side ? invalidSide : invalidTurn) {
  process.stderr.write("invalid request\n");
  early = refused("invalid_request");
} else {
  try {
    token = readFileSync(new URL(".openclaw-gateway-token", import.meta.url), "utf8").trim();
  } catch {
    // An unreadable token file is reported the same way as an empty one.
  }
  if (!token) {
    process.stderr.write("missing gateway token\n");
    early = refused("missing_gateway_token");
  }
}

// Version 2 with `stream: true` writes live assistant text as NDJSON `delta` lines before the outcome line.
const streaming = request.version === 2 && request.stream === true;
// `reportGateway: true` adds a `gateway` object with the gateway's own answer to terminal and uncertain outcomes. It is
// opt-in because an older engine rejects unknown outcome keys and can still run turns through this file mid-deploy.
const reportGateway = request.reportGateway === true;
// `goal: true` starts an OpenClaw goal (`chat.send` with a goal intent) instead of an `agent` turn. Its first run is waited
// on through agent.wait; the engine's own supervisor, not this adapter, ends a goal that never finishes.
const goal = request.goal === true;
// The gateway replays the cached terminal of a duplicate idempotency key, so a retry (`attempt` 2 or 3) of a turn it refused
// unseen runs under its own key and run id. Attempt 1 and an absent `attempt` keep the message id. Everything this adapter
// prints still reports the message id as the run id.
const runKey = request.attempt > 1 ? `${request.messageId}:${request.attempt}` : request.messageId;
// Copied verbatim from each answer correlated to this turn, the last one winning, so the engine classifies on them.
const answerFields = ["status", "summary", "stopReason", "timeoutPhase", "providerStarted", "reason", "pendingInputId",
  "replaySafe", "acceptedAt"];
const deltaIntervalMs = 50;
const deltaByteCap = 1024 * 1024;
// `timeoutSeconds` is the gateway's own run deadline, counted from acceptance. The terminal wait outlasts it by
// `gatewayGraceMs` so the gateway answers first and the abort below stays the exception. The abort confirmation
// window sits inside `totalMs`, which the caller's docker exec deadline (960 s) must outlast.
const gatewayGraceMs = 30_000;
const abortWaitMs = 10_000;
const totalMs = 950_000;
// Each agent.wait asks the gateway for at most this long; it answers a bare timeout only after that long.
const waitSliceMs = 20_000;
// A pause is one describe and one update, so its whole run is bounded far inside any turn deadline.
const pauseMs = 30_000;
// The gateway counts a side question's `timeoutSeconds` from its ack; ours adds the time to connect.
const sideMs = side ? request.timeoutSeconds * 1000 + 10_000 : 0;
// 2026.12.17 answers a side question without the agent's instructions and ignores its timeout.
const sideMinimum = [2026, 12, 18];

const result = early ?? await new Promise((resolve) => {
  let socket;
  const connectId = randomUUID();
  const sessionRequestId = randomUUID();
  const agentId = randomUUID();
  const describeId = randomUUID();
  const updateId = randomUUID();
  let phase = "challenge";
  let runId = null;
  let timer;
  let finished = false;
  const timing = {};
  let live = "";
  let emitted = "";
  let deltaSeq = 0;
  let deltaBytes = 0;
  let lastDeltaWrite = -Infinity;
  let deltaTimer = null;
  let capped = false;
  let blocked = false;
  let aborted = false;
  const gateway = { startSeen: false };
  // Set once an accepted turn is settled through agent.wait: after that only this path may end the outcome.
  let reconcile = null;
  let resumeTimer;
  let terminalAt = Infinity;
  let abortId = null;
  let abortCode = null;
  let sideAt = Infinity;
  const totalAt = performance.now() + totalMs - abortWaitMs;
  const totalTimer = setTimeout(() => fail("total_timeout"), pause ? pauseMs : side ? sideMs : totalMs - abortWaitMs);

  function stamp(step) {
    timing[step] = Math.round(performance.now());
  }

  // Whole lines only: each call hands the stream one complete line, so lines never interleave.
  function writeDelta(line) {
    lastDeltaWrite = performance.now();
    if (process.stdout.write(line)) return;
    if (blocked) return;
    blocked = true;
    process.stdout.once("drain", () => {
      blocked = false;
      scheduleDelta();
    });
  }

  function flushDelta(force) {
    clearTimeout(deltaTimer);
    deltaTimer = null;
    if (finished && !force) return;
    if (capped || live === emitted || (blocked && !force)) return;
    const append = live.startsWith(emitted);
    let text = append ? live.slice(emitted.length) : live;
    const room = deltaByteCap - deltaBytes;
    if (Buffer.byteLength(text) > room) {
      capped = true;
      if (!append) return;
      let bytes = Buffer.from(text).subarray(0, room);
      // Drop a trailing partial UTF-8 sequence so the line stays valid text.
      text = new TextDecoder("utf-8", { fatal: false }).decode(bytes).replace(/\uFFFD+$/, "");
      if (!text) return;
    }
    const line = { kind: "delta", messageId: request.messageId, seq: deltaSeq, text };
    if (!append) line.replace = true;
    deltaSeq += 1;
    deltaBytes += Buffer.byteLength(text);
    emitted = append ? emitted + text : text;
    if (deltaBytes >= deltaByteCap) capped = true;
    writeDelta(`${JSON.stringify(line)}\n`);
  }

  function scheduleDelta() {
    if (deltaTimer !== null || capped || blocked || live === emitted) return;
    const wait = lastDeltaWrite + deltaIntervalMs - performance.now();
    if (wait <= 0) flushDelta(false);
    else deltaTimer = setTimeout(() => flushDelta(false), wait);
  }

  function setLive(text) {
    if (finished || text === live) return;
    live = text;
    scheduleDelta();
  }

  function chatText(message) {
    if (typeof message?.content === "string") return message.content;
    if (!Array.isArray(message?.content)) return "";
    return message.content.filter((part) => part?.type === "text" && typeof part.text === "string")
      .map((part) => part.text).join("");
  }

  // `chat` delta frames mirror the `agent` assistant stream, so only the latter appends; a `chat` frame
  // with `replace: true` and non-empty text is an explicit snapshot (the empty one before final is ignored).
  function onStreamEvent(frame) {
    const body = frame.payload;
    if (!body || typeof body !== "object" || body.runId !== runKey) return;
    if (frame.event === "agent") {
      const data = body.data;
      if (body.stream !== "assistant" || !data || typeof data !== "object") return;
      if (typeof data.text === "string" && data.text) setLive(data.text);
      else if (typeof data.delta === "string" && data.delta) setLive(live + data.delta);
    } else if (frame.event === "chat" && body.state === "delta" && body.replace === true) {
      const text = chatText(body.message);
      if (text) setLive(text);
    }
  }

  function finish(outcome) {
    if (finished) return;
    finished = true;
    clearTimeout(timer);
    clearTimeout(resumeTimer);
    clearTimeout(totalTimer);
    flushDelta(true);
    try {
      socket.close();
    } catch {
      // The outcome is already decided; a failing close must not keep it from being reported.
    }
    if (pause || side) {
      resolve(outcome);
      return;
    }
    // A copy, so a close after the answer cannot change what is reported.
    const answer = reportGateway && outcome.kind !== "not_admitted" ? { gateway: { ...gateway } } : {};
    const reported = outcome.runId === runKey ? { ...outcome, runId: request.messageId } : outcome;
    resolve({ version: 1, messageId: request.messageId, ...reported, ...answer, timing });
  }

  function fail(code) {
    if (side && !aborted && code.endsWith("_timeout") && (phase === "submitted" || phase === "accepted")) {
      abortRun(code);
      return;
    }
    if (pause || side) {
      finish(controlFailed(code));
      return;
    }
    const deadlineCode = code === "terminal_timeout" || code === "total_timeout";
    // The deadline ends only our wait for a goal. The supervisor pauses it explicitly via sessions.goal.update.
    if (phase === "accepted" && !aborted && !goal && deadlineCode && (reconcile === null || reconcile.step === "wait")) {
      abortRun(code);
      return;
    }
    // A failed agent.wait path ends the turn exactly as the loss that started it would have.
    const ended = reconcile?.lossCode && !deadlineCode ? reconcile.lossCode : code;
    if (phase === "challenge" || phase === "connect" || phase === "session") {
      finish({ kind: "not_admitted", admission: "not_submitted", code: ended });
    } else {
      finish({ kind: "uncertain", admission: phase === "accepted" ? "accepted" : "unknown", runId, code: ended });
    }
  }

  // Ending the wait does not stop an accepted run, so a deadline asks the gateway to abort exactly this run, once.
  // Only the original agent response ends the turn as a terminal outcome; without it the turn stays uncertain.
  function abortRun(code) {
    aborted = true;
    abortId = randomUUID();
    abortCode = code;
    const [method, params] = side ? ["chat.abort", { sessionKey: request.sessionKey, runId: runKey }] :
      ["sessions.abort", { key: request.sessionKey, runId }];
    try {
      socket.send(JSON.stringify({ type: "req", id: abortId, method, params }));
    } catch {
      fail(code);
      return;
    }
    deadline(abortWaitMs, code);
  }

  function deadline(ms, code) {
    clearTimeout(timer);
    timer = setTimeout(() => fail(code), ms);
  }

  // A lifecycle start for this run shows the gateway began executing it. Its absence proves nothing: events can be lost.
  function noteStart(frame) {
    const body = frame.payload;
    if ((phase === "submitted" || phase === "accepted") && frame.event === "agent" && body?.runId === runKey &&
        body.stream === "lifecycle" && body.data?.phase === "start") gateway.startSeen = true;
  }

  // The gateway trims the text, then runs /new and /reset as a session reset for an operator.admin caller, which this
  // adapter is. U+200B is not whitespace to that trim, so one in front keeps the text an ordinary turn.
  function neutralizeResetCommand(text) {
    return /^\s*\/(?:new|reset)(?:\s|$)/i.test(text) ? `\u200b${text}` : text;
  }

  function submitAgent() {
    const params = { message: neutralizeResetCommand(request.message), sessionKey: request.sessionKey,
      idempotencyKey: runKey, deliver: false, timeout: request.timeoutSeconds };
    if (request.extraSystemPrompt !== undefined) params.extraSystemPrompt = request.extraSystemPrompt;
    if (request.modelRef !== null) {
      const separator = request.modelRef.indexOf("/");
      params.provider = request.modelRef.slice(0, separator);
      params.model = request.modelRef.slice(separator + 1);
    }
    submit("agent", params);
  }

  // The goal objective is text a user wrote, so it gets the same reset guard. The gateway refuses every other field on a
  // goal start (identity prompt, provider, model, timeout, thinking): the model is pinned on the session instead.
  function submitGoal() {
    submit("chat.send", { sessionKey: request.sessionKey, message: neutralizeResetCommand(request.message),
      idempotencyKey: runKey, intent: { kind: "session-goal-start", version: 1, issuedAtMs: Date.now() } });
  }

  function send(id, method, params) {
    try {
      socket.send(JSON.stringify({ type: "req", id, method, params }));
      return true;
    } catch {
      fail("send_failed");
      return false;
    }
  }

  function submit(method, params) {
    if (!send(agentId, method, params)) return;
    phase = "submitted";
    deadline(20_000, "admission_timeout");
  }

  // A refusal before anything was submitted: a turn was not admitted, a pause or a side question failed.
  function reject(code) {
    finish(controlFailed(code) ?? { kind: "not_admitted", admission: "rejected", code });
  }

  function sendConnect(id) {
    try {
      socket.send(JSON.stringify({ type: "req", id, method: "connect", params: {
        minProtocol: 4, maxProtocol: 4,
        client: { id: "gateway-client", version: "1.0.0", platform: process.platform, mode: "backend" },
        role: "operator", scopes: requiredScopes, caps: [], auth: { token },
      } }));
    } catch {
      fail("send_failed");
    }
  }

  function isHelloOk(frame) {
    return frame.ok === true && frame.payload?.type === "hello-ok" && frame.payload?.protocol === 4 &&
      Array.isArray(frame.payload?.auth?.scopes) &&
      requiredScopes.every((scope) => frame.payload.auth.scopes.includes(scope));
  }

  function armTerminalDeadline() {
    const ms = request.timeoutSeconds * 1000 + gatewayGraceMs;
    terminalAt = performance.now() + ms;
    deadline(ms, "terminal_timeout");
  }

  // The accepted run survives its client socket, but only the same gateway process still knows it: 1012 means the
  // gateway is restarting and a missing bootId leaves no way to tell, so neither resumes. The own abort ends the run.
  function lost(code, closeCode) {
    if (finished) return;
    if (side || (reconcile !== null && !reconcile.original) || phase !== "accepted" || aborted || closeCode === 1012 ||
        typeof gateway.bootId !== "string" || gateway.bootId === "") {
      fail(code);
      return;
    }
    // One reconnect, and it sends only connect and agent.wait: the agent request itself is never sent twice.
    reconcile = { lossCode: code, step: "challenge", connectId: randomUUID(), waitId: null };
    resumeTimer = setTimeout(() => fail("connect_timeout"), 10_000);
    socket = open();
  }

  function waitForRun() {
    const remaining = Math.min(terminalAt, totalAt) - performance.now();
    const timeoutMs = Math.floor(Math.min(waitSliceMs, remaining));
    if (timeoutMs <= 0) {
      fail(terminalAt <= totalAt ? "terminal_timeout" : "total_timeout");
      return;
    }
    reconcile.waitId = randomUUID();
    try {
      socket.send(JSON.stringify({ type: "req", id: reconcile.waitId, method: "agent.wait", params: { runId, timeoutMs } }));
    } catch {
      fail("send_failed");
    }
  }

  function waitAnswer(frame) {
    reconcile.waitId = null;
    const payload = frame.payload;
    if (!frame.ok || !payload || typeof payload !== "object" || Array.isArray(payload) || payload.runId !== runId ||
        typeof payload.status !== "string") {
      fail("wait_rejected");
      return;
    }
    // A bare timeout names no end, so only the deadline settles it.
    if (payload.status === "timeout" && payload.endedAt === undefined) {
      waitForRun();
      return;
    }
    // The live stream is partial after a drop, so only the gateway's own terminal reply may supply the text.
    const reply = payload.terminalReply;
    const text = reply?.disposition === "visible" && typeof reply.text === "string" ? reply.text : "";
    if (typeof payload.endedAt !== "number" || !(payload.status === "timeout" || (payload.status === "ok" && text !== ""))) {
      fail("wait_unsettled");
      return;
    }
    for (const key of ["status", "stopReason", "timeoutPhase", "providerStarted"]) {
      if (payload[key] !== undefined) gateway[key] = payload[key];
    }
    if (typeof payload.error === "string") gateway.error = { message: payload.error };
    gateway.reconciled = true;
    stamp("terminal");
    finish({ kind: "terminal", admission: "accepted", runId, status: payload.status, text: payload.status === "ok" ? text : "",
      code: null });
  }

  function reconcileMessage(frame) {
    if (reconcile.step === "challenge") {
      if (frame.type === "event" && frame.event === "connect.challenge") {
        reconcile.step = "connect";
        sendConnect(reconcile.connectId);
      }
      return;
    }
    if (frame.type === "event") return;
    if (frame.type !== "res" || typeof frame.id !== "string" || typeof frame.ok !== "boolean") {
      fail("invalid_frame");
      return;
    }
    if (aborted) {
      if (frame.id === abortId) fail(abortCode);
      return;
    }
    if (reconcile.step === "connect" && frame.id === reconcile.connectId) {
      if (!isHelloOk(frame) || frame.payload.server?.bootId !== gateway.bootId) {
        fail("connect_rejected");
        return;
      }
      clearTimeout(resumeTimer);
      reconcile.step = "wait";
      waitForRun();
      return;
    }
    if (reconcile.step === "wait" && frame.id === reconcile.waitId) waitAnswer(frame);
  }

  // chat.send answers once, when the goal is started. The first run then goes on without this socket, so its terminal
  // result comes from agent.wait on the original socket, with the one reconnect of a lost socket in `lost`.
  function goalAnswer(frame) {
    if (!frame.ok) {
      const message = frame.error?.message;
      reject(frame.error?.details?.reason === "goal-session-busy" ? "goal_busy" :
        typeof message === "string" && message.includes("goal already exists") ? "goal_exists" : "goal_rejected");
      return;
    }
    const payload = frame.payload;
    if (!payload || typeof payload !== "object" || Array.isArray(payload) || payload.runId !== runKey ||
        payload.status !== "started" || typeof payload.goalId !== "string" || !payload.goalId) {
      fail("invalid_agent_response");
      return;
    }
    runId = payload.runId;
    stamp("accepted");
    phase = "accepted";
    // No per-run deadline: chat.send takes no timeout, so only the total deadline bounds the wait.
    clearTimeout(timer);
    reconcile = { lossCode: null, step: "wait", connectId: null, waitId: null, original: true };
    waitForRun();
  }

  // goal_pause: describe the session and pause its goal only when it is active. An answer that cannot be read is a failure,
  // never a "no_goal", because the caller releases a task on the strength of that answer. The one explicit "no_goal" is
  // the gateway's own answer for a session key it does not know: ok with a session that is null.
  function pauseAnswer(frame) {
    if (phase === "describe" && frame.id === describeId) {
      if (!frame.ok) {
        fail("describe_rejected");
        return;
      }
      const session = frame.payload?.session;
      if (session === null) {
        finish(goalControl("no_goal", null, null));
        return;
      }
      const current = session?.goal ?? null;
      if (!session || typeof session !== "object" || Array.isArray(session) ||
          (current !== null && (typeof current !== "object" || Array.isArray(current) || typeof current.id !== "string" ||
            !current.id || typeof current.status !== "string"))) {
        fail("describe_invalid");
        return;
      }
      if (current === null) {
        finish(goalControl("no_goal", null, null));
      } else if (current.status !== "active") {
        finish(goalControl("not_active", current.status, null));
      } else {
        const params = { action: "pause", sessionKey: request.sessionKey, goalId: current.id, operationId: request.messageId,
          issuedAtMs: Date.now() };
        if (request.note !== "") params.note = request.note;
        if (send(updateId, "sessions.goal.update", params)) phase = "update";
      }
      return;
    }
    if (phase === "update" && frame.id === updateId) {
      if (frame.ok) finish(goalControl("paused", "paused", null));
      else fail("update_rejected");
    }
  }

  function answersSideQuestions(version) {
    const parts = /^(\d+)\.(\d+)\.(\d+)/.exec(version)?.slice(1).map(Number);
    const at = parts?.findIndex((part, index) => part !== sideMinimum[index]);
    return parts !== undefined && (at === -1 || parts[at] > sideMinimum[at]);
  }

  // The gateway reads directives in the question (`/model`, `/think`) for this operator.admin caller, and they change the
  // whole session. U+200B in front of a slash that starts a word keeps it text. The control characters the gateway deletes
  // before it reads directives go first, or a slash behind one would start a word only there.
  function submitSide() {
    const question = request.question.replace(/[\u0001-\u0008\u000b\u000c\u000e-\u001f\u007f]/g, "")
      .replace(/(^|\s)\//g, "$1\u200b/");
    sideAt = performance.now();
    submit("chat.send", { sessionKey: request.sessionKey, message: `/btw ${question}`, idempotencyKey: runKey,
      timeoutMs: request.timeoutSeconds * 1000 });
  }

  function sideResponse(frame) {
    if (aborted) {
      if (frame.id === abortId) fail(abortCode);
      return;
    }
    if (frame.id !== agentId) return;
    if (!frame.ok) {
      finish(sideAnswer("failed", String(frame.error?.message ?? ""), "side_rejected"));
    } else if (frame.payload?.runId !== runKey || frame.payload.status !== "started") {
      fail("invalid_side_response");
    } else {
      phase = "accepted";
      clearTimeout(timer);
    }
  }

  // The answer is one `chat.side_result` event; the `chat` event that ends the run follows it.
  function sideEvent(frame) {
    const body = frame.payload;
    if (aborted || body?.runId !== runKey) return;
    if (frame.event === "chat.side_result") {
      const text = typeof body.text === "string" ? body.text.trim() : "";
      // The gateway ends a question at `timeoutMs` in the words of any other failure; only the time tells them apart.
      const expired = performance.now() - sideAt >= request.timeoutSeconds * 1000;
      // Since OpenClaw 2026.12.21, for a chat that leaves no room for the question: asking again cannot help.
      const tooLarge = text.includes("too large for the side question");
      if (body.isError === true) {
        finish(sideAnswer("failed", text, expired ? "total_timeout" : tooLarge ? "side_chat_too_large" : "side_failed"));
      } else finish(text ? sideAnswer("answered", text, null) : sideAnswer("failed", "", "side_empty"));
    } else if (frame.event === "chat" && ["final", "error", "aborted"].includes(body.state)) {
      finish(sideAnswer("failed", String(body.errorMessage ?? ""), "side_unanswered"));
    }
  }

  // Only the socket currently in use may end the outcome: a late error or close on a replaced one is ignored.
  function open() {
    const ws = new WebSocket("ws://127.0.0.1:18789");
    ws.addEventListener("error", () => {
      if (ws === socket) lost("socket_error");
    });
    ws.addEventListener("close", (event) => {
      if (gateway.close === undefined) gateway.close = { code: event.code, reason: event.reason };
      if (ws === socket) lost("socket_closed", event.code);
    });
    ws.addEventListener("message", (event) => {
      if (ws !== socket) return;
      try {
        handleMessage(event);
      } catch {
        fail("adapter_error");
      }
    });
    return ws;
  }

  deadline(10_000, "connect_timeout");
  socket = open();
  // An error escaping this handler becomes a phase-aware outcome instead of an uncaught exception.
  function handleMessage(event) {
    let frame;
    try {
      frame = JSON.parse(event.data);
    } catch (error) {
      if (!(error instanceof SyntaxError)) throw error;
      fail("invalid_frame");
      return;
    }
    if (!frame || typeof frame !== "object" || Array.isArray(frame)) {
      fail("invalid_frame");
      return;
    }
    if (reconcile !== null) {
      reconcileMessage(frame);
      return;
    }
    if (phase === "challenge" && frame.type === "event" && frame.event === "connect.challenge") {
      phase = "connect";
      sendConnect(connectId);
      return;
    }
    if (frame.type === "event") {
      if (side) sideEvent(frame);
      noteStart(frame);
      if (streaming && phase === "accepted") onStreamEvent(frame);
      return;
    }
    if (frame.type !== "res" || typeof frame.id !== "string" || typeof frame.ok !== "boolean") {
      fail("invalid_frame");
      return;
    }
    if (phase === "connect" && frame.id === connectId) {
      if (!isHelloOk(frame)) {
        reject("connect_rejected");
        return;
      }
      stamp("helloOk");
      // A new bootId means a new gateway process, which no longer knows the runs of the old one.
      gateway.bootId = frame.payload.server?.bootId;
      if (pause) {
        // The connect deadline is spent; the pause deadline set at start covers the two steps that follow.
        if (send(describeId, "sessions.describe", { key: request.sessionKey })) {
          phase = "describe";
          clearTimeout(timer);
        }
        return;
      }
      if (side) {
        if (answersSideQuestions(frame.payload.server?.version)) submitSide();
        else reject("gateway_outdated");
        return;
      }
      if (goal && !(Array.isArray(frame.payload.features?.capabilities) &&
          frame.payload.features.capabilities.includes(goalCapability))) {
        reject("goal_unsupported");
        return;
      }
      // Knowledge grants memory only to sessions with a durable chat type, which an `agent` request never records.
      // An operator `sessions.create` gives a new key one and adopts an existing one unchanged. A key that an earlier
      // bare `agent` request created never gains one and may be refused, so any answer sends the turn (that session
      // runs without Knowledge); until `agent` is sent nothing was submitted, so a missing answer is retryable.
      const created = { key: request.sessionKey, idempotencyKey: `${request.messageId}:session` };
      // A goal start runs on the model its session is pinned to, because chat.send takes none.
      if (goal && request.modelRef !== null) created.model = request.modelRef;
      try {
        socket.send(JSON.stringify({ type: "req", id: sessionRequestId, method: "sessions.create", params: created }));
      } catch {
        fail("send_failed");
        return;
      }
      phase = "session";
      deadline(20_000, "session_timeout");
      return;
    }
    if (pause) {
      pauseAnswer(frame);
      return;
    }
    if (side) {
      sideResponse(frame);
      return;
    }
    if (phase === "session" && frame.id === sessionRequestId) {
      if (!goal) {
        submitAgent();
      } else if (frame.ok) {
        submitGoal();
      } else {
        // Unlike a turn, a goal start gains nothing from a session without its pinned model, so a refusal ends it.
        reject("session_rejected");
      }
      return;
    }
    if (goal && frame.id === agentId) {
      if (phase === "submitted") goalAnswer(frame);
      return;
    }
    if ((phase !== "submitted" && phase !== "accepted") || frame.id !== agentId) return;
    const payload = frame.payload;
    if (!frame.ok && frame.error !== undefined) gateway.error = { code: frame.error?.code, message: frame.error?.message };
    if (!frame.ok && payload === undefined) {
      if (phase === "submitted") finish({ kind: "not_admitted", admission: "rejected", code: "agent_rejected" });
      else fail("agent_response_error");
      return;
    }
    if (!payload || typeof payload !== "object" || Array.isArray(payload) ||
        payload.runId !== runKey || typeof payload.status !== "string") {
      fail("invalid_agent_response");
      return;
    }
    for (const key of answerFields) if (payload[key] !== undefined) gateway[key] = payload[key];
    if (!frame.ok && payload.status !== "error" && payload.status !== "timeout") {
      fail("invalid_agent_response");
      return;
    }
    runId = payload.runId;
    if (payload.status === "accepted") {
      stamp("accepted");
      phase = "accepted";
      armTerminalDeadline();
      return;
    }
    if (payload.status === "in_flight") {
      // Another call owns this run: this one must not wait on it or abort it, so it ends as uncertain at once.
      phase = "accepted";
      fail("in_flight");
      return;
    }
    if (!["ok", "error", "timeout"].includes(payload.status)) {
      fail("invalid_status");
      return;
    }
    if ((payload.result != null && (typeof payload.result !== "object" || Array.isArray(payload.result))) ||
        (payload.status === "ok" && !Array.isArray(payload.result?.payloads)) ||
        (payload.result?.payloads != null && (!Array.isArray(payload.result.payloads) ||
          payload.result.payloads.some((item) => !item || typeof item !== "object" || Array.isArray(item) ||
            (item.text !== undefined && typeof item.text !== "string"))))) {
      fail("invalid_terminal");
      return;
    }
    const text = (payload.result?.payloads ?? []).filter((item) => typeof item?.text === "string")
      .map((item) => item.text).join("\n");
    stamp("terminal");
    finish({ kind: "terminal", admission: "accepted", runId, status: payload.status, text, code: null });
  }
});
// Exit once the outcome (and every delta line queued before it) is flushed, even if the close handshake
// never completes or another handle stays open.
process.stdout.write(`${JSON.stringify(result)}\n`, () => process.exit(0));
