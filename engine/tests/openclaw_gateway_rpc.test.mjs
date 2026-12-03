import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdtempSync, copyFileSync, readFileSync, writeFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import test from "node:test";

const source = join(dirname(fileURLToPath(import.meta.url)), "../connectors/openclaw-dispatcher/gateway-rpc.mjs");
const messageId = "72561c0a-7b00-4ea3-a89b-37f06f93c334";
const fixturePath = join(dirname(fileURLToPath(import.meta.url)), "fixtures/openclaw_agent_events_2026_11_1.jsonl");
const preload = `
import { readFileSync } from "node:fs";
if (process.env.SCENARIO === "session_timeout" || process.env.SCENARIO === "admission_timeout") {
  const realSetTimeout = globalThis.setTimeout;
  globalThis.setTimeout = (fn, ms, ...args) => realSetTimeout(fn, ms === 20000 ? 5 : ms, ...args);
}
// The terminal wait (900 s run timeout + 30 s grace) or the total deadline (950 s - 10 s) fires at once and the 10 s abort window shrinks.
const abortScenario = /^abort_(terminal|total)_/.exec(process.env.SCENARIO);
if (abortScenario) {
  const realSetTimeout = globalThis.setTimeout;
  const expiry = abortScenario[1] === "terminal" ? 930000 : 940000;
  globalThis.setTimeout = (fn, ms, ...args) => realSetTimeout(fn, ms === expiry ? 5 : ms === 10000 ? 50 : ms, ...args);
}
class FakeSocket {
  constructor(url) {
    if (url !== "ws://127.0.0.1:18789") throw Error("wrong endpoint");
    this.listeners = {};
    if (process.env.SCENARIO === "hung_close") setInterval(() => {}, 1000);
    queueMicrotask(() => this.emit({type:"event",event:"connect.challenge"}));
  }
  addEventListener(name, fn) { this.listeners[name] = fn; }
  emit(frame) { this.listeners.message({data: JSON.stringify(frame)}); }
  close() { if (process.env.SCENARIO === "close_throws") throw new TypeError("close failed"); }
  send(raw) {
    if (process.env.SCENARIO === "connect_send_error") throw new TypeError("boom");
    const frame = JSON.parse(raw);
    this.methods = [...(this.methods ?? []), frame.method];
    if (frame.method === "sessions.create") {
      if (JSON.stringify(this.methods) !== JSON.stringify(["connect", "sessions.create"]) ||
          JSON.stringify(frame.params) !== JSON.stringify({key:"agent:main:hook:maraclaw:session",
            idempotencyKey:process.env.MESSAGE_ID + ":session"}))
        throw Error("bad session request");
      if (process.env.SCENARIO === "session_send_error") throw new TypeError("boom");
      queueMicrotask(() => {
        if (process.env.SCENARIO === "session_timeout") return;
        if (process.env.SCENARIO === "session_close") { this.listeners.close({code:1006, reason:""}); return; }
        if (process.env.SCENARIO === "session_reject") {
          this.emit({type:"res",id:frame.id,ok:false,error:{code:"UNAVAILABLE",
            message:"Session is still active; retry workspace preparation after its work finishes."}});
          return;
        }
        if (process.env.SCENARIO === "session_malformed") { this.emit({type:"res",id:frame.id,ok:true,payload:{ok:true}}); return; }
        this.emit({type:"res",id:"unrelated",ok:true,payload:{}});
        this.emit({type:"res",id:frame.id,ok:true,payload:{ok:true,key:frame.params.key,sessionId:"s-1",
          entry:{chatType:"direct"},runStarted:false}});
      });
      return;
    }
    if (frame.method === "connect") {
      if (frame.params.auth.token !== "secret" || frame.params.minProtocol !== 4 || frame.params.maxProtocol !== 4)
        throw Error("bad connect");
      const protocol = process.env.SCENARIO === "protocol" ? 3 : 4;
      const server = JSON.parse(readFileSync(process.env.STREAM_FILE, "utf8"))?.server;
      queueMicrotask(() => this.emit({type:"res",id:frame.id,ok:true,payload:{type:"hello-ok",protocol,server,
        auth:{scopes:["operator.read","operator.write","operator.admin"]}}}));
      return;
    }
    if (frame.method === "sessions.abort") {
      process.stderr.write("ABORT " + JSON.stringify(frame.params) + "\\n");
      if (!process.env.SCENARIO.startsWith("abort_")) return;
      queueMicrotask(() => {
        this.emit({type:"res",id:frame.id,ok:true,payload:{ok:true,abortedRunId:frame.params.runId,status:"aborted"}});
        if (!process.env.SCENARIO.endsWith("_unconfirmed")) this.emit({type:"res",id:this.agentRequestId,ok:true,
          payload:{runId:process.env.MESSAGE_ID,status:"timeout",summary:"aborted",stopReason:"rpc"}});
      });
      return;
    }
    if (frame.method === "agent" && ["session_close", "session_timeout", "session_send_error"].includes(process.env.SCENARIO))
      process.stderr.write("agent sent");
    if (frame.method !== "agent" || JSON.stringify(this.methods) !== JSON.stringify(["connect", "sessions.create", "agent"]) ||
        frame.params.idempotencyKey !== process.env.MESSAGE_ID ||
        frame.params.sessionKey !== "agent:main:hook:maraclaw:session" || frame.params.deliver !== false ||
        frame.params.provider !== "provider" || frame.params.model !== "model/sub" || frame.params.timeout !== 900)
      throw Error("bad agent request");
    this.agentRequestId = frame.id;
    if (process.env.SCENARIO === "send_failed") throw new DOMException("closed", "InvalidStateError");
    if (process.env.SCENARIO === "send_error") throw new TypeError("boom");
    const send = (payload) => this.emit({type:"res",id:frame.id,ok:true,payload});
    queueMicrotask(() => {
      if (process.env.SCENARIO === "replay") {
        for (const step of JSON.parse(readFileSync(process.env.STREAM_FILE, "utf8")).steps) {
          if (step.close) this.listeners.close(step.close);
          else if (step.type === "event") this.emit(step);
          else this.emit({type:"res",id:frame.id,...step});
        }
        return;
      }
      if (process.env.SCENARIO === "disconnect") { this.listeners.close({code:1006, reason:""}); return; }
      if (process.env.SCENARIO === "reject") { this.emit({type:"res",id:frame.id,ok:false}); return; }
      if (process.env.SCENARIO === "mismatch") { send({runId:"wrong",status:"accepted"}); return; }
      if (process.env.SCENARIO === "malformed") { this.emit({type:"res",id:frame.id}); return; }
      if (process.env.SCENARIO === "bad_payload") { send({runId:process.env.MESSAGE_ID,status:"ok",result:{payloads:[null]}}); return; }
      if (process.env.SCENARIO === "inflight") { send({runId:process.env.MESSAGE_ID,status:"in_flight"}); return; }
      if (process.env.SCENARIO === "admission_timeout") return;
      if (process.env.SCENARIO === "negative_mismatch") {
        this.emit({type:"res",id:frame.id,ok:false,payload:{runId:"wrong",status:"error"}}); return;
      }
      if (process.env.SCENARIO === "negative_malformed") {
        this.emit({type:"res",id:frame.id,ok:false,payload:{runId:process.env.MESSAGE_ID,status:"error",result:{payloads:[null]}}}); return;
      }
      if (process.env.SCENARIO === "negative_ok") {
        this.emit({type:"res",id:frame.id,ok:false,payload:{runId:process.env.MESSAGE_ID,status:"ok",result:{payloads:[]}}}); return;
      }
      if (process.env.SCENARIO === "negative_bad_result") {
        this.emit({type:"res",id:frame.id,ok:false,payload:{runId:process.env.MESSAGE_ID,status:"timeout",result:"bad"}}); return;
      }
      if (process.env.SCENARIO.startsWith("terminal_")) {
        const [, status, mode] = process.env.SCENARIO.split("_");
        if (mode === "accepted") send({runId:process.env.MESSAGE_ID,status:"accepted"});
        this.emit({type:"res",id:frame.id,ok:false,payload:{runId:process.env.MESSAGE_ID,status}}); return;
      }
      if (process.env.SCENARIO === "prompt") {
        send({runId:process.env.MESSAGE_ID,status:"ok",result:{payloads:[{text:frame.params.extraSystemPrompt ?? "<absent>"}]}});
        return;
      }
      if (process.env.SCENARIO === "message") {
        send({runId:process.env.MESSAGE_ID,status:"ok",result:{payloads:[{text:frame.params.message}]}});
        return;
      }
      if (process.env.SCENARIO !== "cached") send({runId:process.env.MESSAGE_ID,status:"accepted"});
      if (process.env.SCENARIO.startsWith("abort_")) return;
      if (process.env.SCENARIO === "accepted_disconnect") { this.listeners.close({code:1006, reason:""}); return; }
      if (process.env.SCENARIO === "handler_throws") { this.listeners.message({get data() { throw new RangeError("boom"); }}); return; }
      if (process.env.SCENARIO === "accepted_reject") { this.emit({type:"res",id:frame.id,ok:false}); return; }
      if (process.env.SCENARIO === "accepted_negative_mismatch") {
        this.emit({type:"res",id:frame.id,ok:false,payload:{runId:"wrong",status:"error"}}); return;
      }
      if (process.env.SCENARIO === "stream") {
        const { events, gapMs, terminalText } = JSON.parse(readFileSync(process.env.STREAM_FILE, "utf8"));
        const emitAll = (index) => {
          if (index === events.length) {
            send({runId:process.env.MESSAGE_ID,status:"ok",result:{payloads:[{text:terminalText}]}});
            return;
          }
          this.emit(events[index]);
          if (gapMs > 0) setTimeout(() => emitAll(index + 1), gapMs); else emitAll(index + 1);
        };
        emitAll(0);
        return;
      }
      const terminal = () => send({runId:process.env.MESSAGE_ID,status:"ok",result:{payloads:[{text:"first"},{text:"second"}]}});
      if (process.env.SCENARIO === "slow") { setTimeout(terminal, 15); return; }
      terminal();
    });
  }
}
globalThis.WebSocket = FakeSocket;
`;

function spawnAdapter(scenario, requestOverrides, streamScript = null, tokenFile = "secret") {
  const directory = mkdtempSync(join(tmpdir(), "gateway-rpc-"));
  try {
    copyFileSync(source, join(directory, "gateway-rpc.mjs"));
    if (tokenFile !== null) writeFileSync(join(directory, ".openclaw-gateway-token"), tokenFile);
    writeFileSync(join(directory, "preload.mjs"), preload);
    writeFileSync(join(directory, "stream.json"), JSON.stringify(streamScript));
    writeFileSync(join(directory, "request.json"), JSON.stringify({version:1, messageId,
      sessionKey:"agent:main:hook:maraclaw:session", message:"hello", modelRef:"provider/model/sub", timeoutSeconds:900,
      ...requestOverrides}));
    const child = spawnSync(process.execPath, ["--import", join(directory, "preload.mjs"),
      join(directory, "gateway-rpc.mjs"), join(directory, "request.json")], {
      encoding:"utf8", timeout:5000, maxBuffer:16 * 1024 * 1024,
      env:{...process.env, SCENARIO:scenario, MESSAGE_ID:messageId, STREAM_FILE:join(directory, "stream.json")},
    });
    return child;
  } finally {
    rmSync(directory, {recursive:true, force:true});
  }
}

function runRaw(scenario) {
  const child = spawnAdapter(scenario, {});
  assert.equal(child.status, 0, child.stderr);
  return JSON.parse(child.stdout);
}

// Failures before any socket opens emit exactly this one line (no timing) and exit 0.
function assertNotSubmitted(child, code) {
  assert.equal(child.status, 0, `${child.error ?? ""}${child.stderr}`);
  assert.equal(child.stdout, `${JSON.stringify({version:1, messageId, kind:"not_admitted", admission:"not_submitted", code})}\n`);
}

function run(scenario) {
  const { timing, ...outcome } = runRaw(scenario);
  assert.ok(timing && typeof timing === "object" && !Array.isArray(timing), `${scenario}: timing object`);
  for (const [step, value] of Object.entries(timing)) {
    assert.ok(["helloOk", "accepted", "terminal"].includes(step), `${scenario}: unexpected timing key ${step}`);
    assert.ok(Number.isInteger(value) && value >= 0, `${scenario}: ${step} is a non-negative integer`);
  }
  return outcome;
}

test("accepted and cached terminal results preserve ordered text", () => {
  for (const scenario of ["accepted", "cached"]) {
    assert.deepEqual(run(scenario), {version:1, messageId, kind:"terminal", admission:"accepted",
      runId:messageId, status:"ok", text:"first\nsecond", code:null});
  }
});

test("a missing or empty gateway token is conclusively not submitted", () => {
  for (const tokenFile of [null, "", " \n"]) {
    assertNotSubmitted(spawnAdapter("accepted", {}, null, tokenFile), "missing_gateway_token");
  }
});

test("an invalid request with a valid messageId is conclusively not submitted", () => {
  const child = spawnAdapter("accepted", {message:""});
  assertNotSubmitted(child, "invalid_request");
  assert.match(child.stderr, /invalid request/);
});

test("a request without a UUID string messageId still fails without an outcome", () => {
  for (const invalid of [undefined, null, "wrong", 123, [messageId]]) {
    const child = spawnAdapter("accepted", {messageId:invalid});
    assert.notEqual(child.status, 0);
    assert.equal(child.stdout, "");
    assert.match(child.stderr, /invalid request/);
  }
});

test("a terminal outcome exits even when close hangs with a live handle or throws", () => {
  for (const scenario of ["hung_close", "close_throws"]) {
    const child = spawnAdapter(scenario, {});
    assert.equal(child.status, 0, `${child.error ?? ""}${child.stderr}`);
    assert.equal(child.stderr, "");
    const { timing, ...outcome } = JSON.parse(child.stdout);
    assert.deepEqual(outcome, {version:1, messageId, kind:"terminal", admission:"accepted",
      runId:messageId, status:"ok", text:"first\nsecond", code:null});
    assert.ok(Number.isInteger(timing.terminal));
    assert.equal(child.stdout.split("\n").length, 2);
  }
});

test("unexpected send errors after the challenge are conclusively not submitted", () => {
  for (const scenario of ["connect_send_error", "send_error"]) {
    const child = spawnAdapter(scenario, {});
    assert.equal(child.status, 0, child.stderr);
    assert.equal(child.stderr, "");
    const { timing, ...outcome } = JSON.parse(child.stdout);
    assert.deepEqual(outcome, {version:1, messageId, kind:"not_admitted", admission:"not_submitted", code:"send_failed"});
    assert.deepEqual(Object.keys(timing), scenario === "connect_send_error" ? [] : ["helloOk"]);
  }
});

test("a refused or odd session answer still runs the turn, which is then without Knowledge", () => {
  for (const scenario of ["session_reject", "session_malformed"]) {
    const child = spawnAdapter(scenario, {});
    assert.equal(child.status, 0, `${scenario}: ${child.error ?? ""}${child.stderr}`);
    assert.equal(child.stderr, "", scenario);
    const { timing, ...outcome } = JSON.parse(child.stdout);
    assert.deepEqual(outcome, {version:1, messageId, kind:"terminal", admission:"accepted", runId:messageId,
      status:"ok", text:"first\nsecond", code:null}, scenario);
    assert.deepEqual(Object.keys(timing), ["helloOk", "accepted", "terminal"], scenario);
  }
});

test("a session step without an answer is conclusively not submitted and no agent request is sent", () => {
  for (const [scenario, code] of [
    ["session_close", "socket_closed"],
    ["session_timeout", "session_timeout"],
    ["session_send_error", "send_failed"],
  ]) {
    const child = spawnAdapter(scenario, {});
    assert.equal(child.status, 0, `${scenario}: ${child.error ?? ""}${child.stderr}`);
    assert.equal(child.stderr, "", `${scenario}: no agent request after a failed session step`);
    const { timing, ...outcome } = JSON.parse(child.stdout);
    assert.deepEqual(outcome, {version:1, messageId, kind:"not_admitted", admission:"not_submitted", code}, scenario);
    assert.deepEqual(Object.keys(timing), ["helloOk"], scenario);
  }
});

test("unexpected message handler errors preserve the accepted phase", () => {
  const child = spawnAdapter("handler_throws", {});
  assert.equal(child.status, 0, child.stderr);
  assert.equal(child.stderr, "");
  const { timing, ...outcome } = JSON.parse(child.stdout);
  assert.deepEqual(outcome, {version:1, messageId, kind:"uncertain", admission:"accepted", runId:messageId, code:"adapter_error"});
  assert.deepEqual(Object.keys(timing), ["helloOk", "accepted"]);
});

test("an optional system prompt addendum is forwarded verbatim and must be a non-empty string", () => {
  const forwarded = spawnAdapter("prompt", {extraSystemPrompt:"keep your persona\nnever name the model"});
  assert.equal(forwarded.status, 0, forwarded.stderr);
  assert.equal(JSON.parse(forwarded.stdout).text, "keep your persona\nnever name the model");
  const absent = spawnAdapter("prompt", {});
  assert.equal(absent.status, 0, absent.stderr);
  assert.equal(JSON.parse(absent.stdout).text, "<absent>");
  for (const invalid of ["", 5, null]) {
    const child = spawnAdapter("prompt", {extraSystemPrompt:invalid});
    assertNotSubmitted(child, "invalid_request");
    assert.match(child.stderr, /invalid request/);
  }
});

// The gateway trims the text and then runs /new and /reset as a session reset, so only those two get the U+200B prefix.
test("text the gateway would run as /new or /reset is sent behind U+200B and any other text untouched", () => {
  const sentText = (message) => {
    const child = spawnAdapter("message", {message});
    assert.equal(child.status, 0, `${JSON.stringify(message)}: ${child.error ?? ""}${child.stderr}`);
    return JSON.parse(child.stdout).text;
  };
  for (const message of ["/new", "/NEW", "/Reset", " /reset please", "/new\nplease continue", "\n \t/reset"]) {
    assert.equal(sentText(message), `\u200b${message}`, JSON.stringify(message));
  }
  for (const message of ["hello", "/newsletter", "/resetfoo", "/tmp/foo is missing", "/status", "/model openai/gpt", "please /new",
    "line\n/new", "\u200b/new"]) {
    assert.equal(sentText(message), message, JSON.stringify(message));
  }
});

test("correlated negative terminal responses are accepted with or without prior admission", () => {
  for (const status of ["error", "timeout"]) {
    for (const mode of ["accepted", "cached"]) {
      assert.deepEqual(run(`terminal_${status}_${mode}`), {version:1, messageId, kind:"terminal", admission:"accepted",
        runId:messageId, status, text:"", code:null});
    }
  }
});

test("unsafe or rejected admission is distinguished", () => {
  for (const [scenario, kind, admission, code] of [
    ["protocol", "not_admitted", "rejected", "connect_rejected"],
    ["reject", "not_admitted", "rejected", "agent_rejected"],
    ["accepted_reject", "uncertain", "accepted", "agent_response_error"],
    ["negative_mismatch", "uncertain", "unknown", "invalid_agent_response"],
    ["accepted_negative_mismatch", "uncertain", "accepted", "invalid_agent_response"],
    ["negative_malformed", "uncertain", "unknown", "invalid_terminal"],
    ["negative_bad_result", "uncertain", "unknown", "invalid_terminal"],
    ["negative_ok", "uncertain", "unknown", "invalid_agent_response"],
    ["disconnect", "uncertain", "unknown", "socket_closed"],
    ["accepted_disconnect", "uncertain", "accepted", "socket_closed"],
    ["mismatch", "uncertain", "unknown", "invalid_agent_response"],
    ["inflight", "uncertain", "accepted", "in_flight"],
    ["send_failed", "not_admitted", "not_submitted", "send_failed"],
    ["malformed", "uncertain", "unknown", "invalid_frame"],
    ["bad_payload", "uncertain", "unknown", "invalid_terminal"],
  ]) {
    const result = run(scenario);
    assert.equal(result.kind, kind);
    assert.equal(result.admission, admission);
    assert.equal(result.code, code);
  }
});

// Answers of a real 2026.12.1 gateway, copied from lab/results/B2-P3/<source>.frames.jsonl at the listed lines with
// `result.meta` dropped. A recorded runId is that turn's idempotency key, so the replay retargets it to `messageId`.
const bootId = "e4946645-975a-4933-8196-b480cf242c39";
const recordedTurns = [
  {source:"B2-P3-1-align/turn lines 11,12,24", recordedRunId:"ee8ba783-d062-4d3c-ae89-dc74cf3c8b6a", bootId, steps:[
    {"ok":true,"payload":{"runId":"ee8ba783-d062-4d3c-ae89-dc74cf3c8b6a","sessionKey":"agent:main:hook:maraclaw:141f04ea-0eed-457e-9e8e-7a2c91061abf","agentId":"main","status":"accepted","acceptedAt":1796292911656}},
    {"type":"event","event":"agent","payload":{"runId":"ee8ba783-d062-4d3c-ae89-dc74cf3c8b6a","sessionKey":"agent:main:hook:maraclaw:141f04ea-0eed-457e-9e8e-7a2c91061abf","sessionId":"afa4e73c-5702-48c6-8fd0-1c2a7fd9e8d1","agentId":"main","stream":"lifecycle","data":{"phase":"start","startedAt":1796292914405},"seq":1,"ts":1796292914406},"seq":1,"recipientProfileId":"gateway-owner"},
    {"ok":true,"payload":{"runId":"ee8ba783-d062-4d3c-ae89-dc74cf3c8b6a","status":"ok","summary":"completed","result":{"payloads":[{"text":"lab4 E1 norm","mediaUrl":null}],"sourceReplyDeliveryState":"missing"}}},
  ], outcome:{kind:"terminal", admission:"accepted", status:"ok", text:"lab4 E1 norm", code:null},
  gateway:{startSeen:true, bootId, status:"ok", summary:"completed", acceptedAt:1796292911656}},
  {source:"B2-P3-2-align/turn lines 11,12,19 (run timeout)", recordedRunId:"8cb6ae57-f3ad-4e67-9433-a2b208bd3c30", bootId, steps:[
    {"ok":true,"payload":{"runId":"8cb6ae57-f3ad-4e67-9433-a2b208bd3c30","sessionKey":"agent:main:hook:maraclaw:26de2443-5513-4278-bf89-5fc36581c289","agentId":"main","status":"accepted","acceptedAt":1796292922992}},
    {"type":"event","event":"agent","payload":{"runId":"8cb6ae57-f3ad-4e67-9433-a2b208bd3c30","sessionKey":"agent:main:hook:maraclaw:26de2443-5513-4278-bf89-5fc36581c289","sessionId":"085839d8-57ce-48f4-97c2-a58e9fac5d5b","agentId":"main","stream":"lifecycle","data":{"phase":"start","startedAt":1796292924144},"seq":1,"ts":1796292924144},"seq":1,"recipientProfileId":"gateway-owner"},
    {"ok":true,"payload":{"runId":"8cb6ae57-f3ad-4e67-9433-a2b208bd3c30","status":"timeout","summary":"aborted","timeoutPhase":"provider","providerStarted":true,"result":{"payloads":[{"text":"Request timed out before a response was generated: the run reached its 10s limit. Please try again, or raise the limit with `--timeout <seconds>` for `openclaw agent`, or `agents.defaults.timeoutSeconds` in your config.","isError":true,"mediaUrl":null}],"sourceReplyDeliveryState":"missing"}}},
  ], outcome:{kind:"terminal", admission:"accepted", status:"timeout", code:null,
    text:"Request timed out before a response was generated: the run reached its 10s limit. Please try again, or raise the limit with `--timeout <seconds>` for `openclaw agent`, or `agents.defaults.timeoutSeconds` in your config."},
  gateway:{startSeen:true, bootId, status:"timeout", summary:"aborted", timeoutPhase:"provider", providerStarted:true, acceptedAt:1796292922992}},
  // The second step is the start of the turn holding the session (B2-P3-3-align/running line 12), which the gateway
  // broadcasts to every operator connection: a start for another run must not count.
  {source:"B2-P3-3-align/queued lines 11,14,15 (own queue timeout)", recordedRunId:"b314ff84-ce8b-4da8-9d47-57d6ca7c8b7d", bootId, steps:[
    {"ok":true,"payload":{"runId":"b314ff84-ce8b-4da8-9d47-57d6ca7c8b7d","sessionKey":"agent:main:hook:maraclaw:9181bfc1-7ed5-4a46-9651-b0d707749f97","agentId":"main","status":"accepted","acceptedAt":1796292937116}},
    {"type":"event","event":"agent","payload":{"runId":"697b2890-1283-4715-a7a9-5427c7f29aeb","sessionKey":"agent:main:hook:maraclaw:9181bfc1-7ed5-4a46-9651-b0d707749f97","sessionId":"fd12fa88-7e35-4fa1-8f08-1a114d29d303","agentId":"main","stream":"lifecycle","data":{"phase":"start","startedAt":1796292936514},"seq":1,"ts":1796292936514},"seq":1,"recipientProfileId":"gateway-owner"},
    {"type":"event","event":"agent","payload":{"runId":"b314ff84-ce8b-4da8-9d47-57d6ca7c8b7d","sessionKey":"agent:main:hook:maraclaw:9181bfc1-7ed5-4a46-9651-b0d707749f97","sessionId":"fd12fa88-7e35-4fa1-8f08-1a114d29d303","agentId":"main","stream":"lifecycle","data":{"phase":"end","status":"cancelled","aborted":true,"stopReason":"timeout","executionStarted":false,"providerStarted":false,"timeoutPhase":"queue","endedAt":1796292942116},"seq":1,"ts":1796292942116},"seq":3,"recipientProfileId":"gateway-owner"},
    {"ok":true,"payload":{"runId":"b314ff84-ce8b-4da8-9d47-57d6ca7c8b7d","agentId":"main","status":"timeout","summary":"Input 991efd03-8bd1-4400-b21d-a2e4d19d39c5 was withdrawn before its turn started and was not delivered. Raise --timeout and retry.","stopReason":"timeout","timeoutPhase":"queue","providerStarted":false,"reason":"input_withdrawn_before_turn","pendingInputId":"991efd03-8bd1-4400-b21d-a2e4d19d39c5"}},
  ], outcome:{kind:"terminal", admission:"accepted", status:"timeout", text:"", code:null},
  gateway:{startSeen:false, bootId, status:"timeout",
    summary:"Input 991efd03-8bd1-4400-b21d-a2e4d19d39c5 was withdrawn before its turn started and was not delivered. Raise --timeout and retry.",
    stopReason:"timeout", timeoutPhase:"queue", providerStarted:false, reason:"input_withdrawn_before_turn",
    pendingInputId:"991efd03-8bd1-4400-b21d-a2e4d19d39c5", acceptedAt:1796292937116}},
  {source:"B2-P3-7-align/queued-turn lines 11,13,14 (queued turn aborted)", recordedRunId:"09ee2835-a42e-45d8-b0c7-6ba6690ad69f", bootId, steps:[
    {"ok":true,"payload":{"runId":"09ee2835-a42e-45d8-b0c7-6ba6690ad69f","sessionKey":"agent:main:hook:maraclaw:ffe81af2-d912-47c0-8a25-102deac330d1","agentId":"main","status":"accepted","acceptedAt":1796293146019}},
    {"type":"event","event":"agent","payload":{"runId":"09ee2835-a42e-45d8-b0c7-6ba6690ad69f","sessionKey":"agent:main:hook:maraclaw:ffe81af2-d912-47c0-8a25-102deac330d1","sessionId":"e9b79ab6-5d44-4383-a552-93dd5b741459","agentId":"main","stream":"lifecycle","data":{"phase":"end","status":"cancelled","aborted":true,"stopReason":"rpc","executionStarted":false,"providerStarted":false,"endedAt":1796293146320},"seq":1,"ts":1796293146320},"seq":2,"recipientProfileId":"gateway-owner"},
    {"ok":true,"payload":{"runId":"09ee2835-a42e-45d8-b0c7-6ba6690ad69f","agentId":"main","status":"timeout","summary":"Input 913bdf03-16e7-44fb-b2b0-13cf7768e18f was withdrawn before its turn started and was not delivered. Resend it when ready.","stopReason":"rpc","timeoutPhase":"queue","providerStarted":false,"reason":"input_withdrawn_before_turn","pendingInputId":"913bdf03-16e7-44fb-b2b0-13cf7768e18f"}},
  ], outcome:{kind:"terminal", admission:"accepted", status:"timeout", text:"", code:null},
  gateway:{startSeen:false, bootId, status:"timeout",
    summary:"Input 913bdf03-16e7-44fb-b2b0-13cf7768e18f was withdrawn before its turn started and was not delivered. Resend it when ready.",
    stopReason:"rpc", timeoutPhase:"queue", providerStarted:false, reason:"input_withdrawn_before_turn",
    pendingInputId:"913bdf03-16e7-44fb-b2b0-13cf7768e18f", acceptedAt:1796293146019}},
  // The close after the answer ends nothing, so it is not reported.
  {source:"B2-P3-45-stop-align/queued lines 11,12,13,15 (queued turn at gateway stop)", recordedRunId:"176c824a-507b-4053-a96c-a98fa0d5ff4f", bootId, steps:[
    {"ok":true,"payload":{"runId":"176c824a-507b-4053-a96c-a98fa0d5ff4f","sessionKey":"agent:main:hook:maraclaw:e925fff9-7230-4fe8-ba2d-c692b50fa491","agentId":"main","status":"accepted","acceptedAt":1796293246279}},
    {"type":"event","event":"shutdown","payload":{"reason":"gateway stopping"},"seq":1,"recipientProfileId":"gateway-owner"},
    {"ok":true,"payload":{"runId":"176c824a-507b-4053-a96c-a98fa0d5ff4f","agentId":"main","status":"timeout","summary":"aborted","stopReason":"restart","timeoutPhase":"queue","providerStarted":false}},
    {"close":{"code":1012,"reason":"service restart"}},
  ], outcome:{kind:"terminal", admission:"accepted", status:"timeout", text:"", code:null},
  gateway:{startSeen:false, bootId, status:"timeout", summary:"aborted", stopReason:"restart", timeoutPhase:"queue",
    providerStarted:false, acceptedAt:1796293246279}},
  {source:"B2-P3-45-stop-align/running lines 11,12,14,15 (running turn at gateway stop)", recordedRunId:"fd89d9d2-99a2-4c4b-9407-367edca600e2", bootId, steps:[
    {"ok":true,"payload":{"runId":"fd89d9d2-99a2-4c4b-9407-367edca600e2","sessionKey":"agent:main:hook:maraclaw:e925fff9-7230-4fe8-ba2d-c692b50fa491","agentId":"main","status":"accepted","acceptedAt":1796293242701}},
    {"type":"event","event":"agent","payload":{"runId":"fd89d9d2-99a2-4c4b-9407-367edca600e2","sessionKey":"agent:main:hook:maraclaw:e925fff9-7230-4fe8-ba2d-c692b50fa491","sessionId":"f11d1e71-6b0f-4470-afa5-f28ed1d5623c","agentId":"main","stream":"lifecycle","data":{"phase":"start","startedAt":1796293245068},"seq":1,"ts":1796293245068},"seq":1,"recipientProfileId":"gateway-owner"},
    {"type":"event","event":"shutdown","payload":{"reason":"gateway stopping"},"seq":3,"recipientProfileId":"gateway-owner"},
    {"close":{"code":1012,"reason":"service restart"}},
  ], outcome:{kind:"uncertain", admission:"accepted", code:"socket_closed"},
  gateway:{startSeen:true, bootId, status:"accepted", acceptedAt:1796293242701, close:{code:1012, reason:"service restart"}}},
  {source:"B2-P3-45-stop-align/resend-e1 lines 11,13,16 (completed key sent again after a restart)",
    recordedRunId:"ee8ba783-d062-4d3c-ae89-dc74cf3c8b6a", bootId:"c5efb629-09c1-476f-a3e5-453991d23c23", steps:[
    {"ok":true,"payload":{"runId":"ee8ba783-d062-4d3c-ae89-dc74cf3c8b6a","sessionKey":"agent:main:hook:maraclaw:141f04ea-0eed-457e-9e8e-7a2c91061abf","agentId":"main","status":"accepted","acceptedAt":1796293379285}},
    {"type":"event","event":"agent","payload":{"runId":"ee8ba783-d062-4d3c-ae89-dc74cf3c8b6a","stream":"lifecycle","data":{"phase":"error","startedAt":1796293379466,"endedAt":1796293379954,"error":"Input completion retry conflicts with the committed input","executionStarted":false,"providerStarted":false,"executionSettled":true},"sessionKey":"agent:main:hook:maraclaw:141f04ea-0eed-457e-9e8e-7a2c91061abf","sessionId":"afa4e73c-5702-48c6-8fd0-1c2a7fd9e8d1","agentId":"main","seq":2,"ts":1796293379955},"seq":2,"recipientProfileId":"gateway-owner"},
    {"ok":false,"payload":{"runId":"ee8ba783-d062-4d3c-ae89-dc74cf3c8b6a","status":"error","summary":"Input completion retry conflicts with the committed input"},"error":{"code":"UNAVAILABLE","message":"Input completion retry conflicts with the committed input"}},
  ], outcome:{kind:"terminal", admission:"accepted", status:"error", text:"", code:null},
  gateway:{startSeen:false, bootId:"c5efb629-09c1-476f-a3e5-453991d23c23", status:"error",
    summary:"Input completion retry conflicts with the committed input", acceptedAt:1796293379285,
    error:{code:"UNAVAILABLE", message:"Input completion retry conflicts with the committed input"}}},
];

function replayTurn({ recordedRunId, bootId, steps }, request) {
  const retarget = (step) => JSON.parse(JSON.stringify(step).replaceAll(recordedRunId, messageId));
  const child = spawnAdapter("replay", request, {server:{version:"2026.12.1", bootId}, steps:steps.map(retarget)});
  assert.equal(child.status, 0, `${child.error ?? ""}${child.stderr}`);
  const { timing, ...outcome } = JSON.parse(child.stdout);
  return outcome;
}

test("reportGateway adds the recorded gateway answer verbatim and leaves the outcome itself unchanged", () => {
  for (const turn of recordedTurns) {
    const outcome = {version:1, messageId, runId:messageId, ...turn.outcome};
    assert.deepEqual(replayTurn(turn, {reportGateway:true}), {...outcome, gateway:turn.gateway}, turn.source);
    for (const request of [{}, {reportGateway:false}]) assert.deepEqual(replayTurn(turn, request), outcome, turn.source);
  }
});

test("reportGateway must be a boolean and a turn that was not admitted carries no gateway answer", () => {
  for (const invalid of ["yes", 1, null]) {
    assertNotSubmitted(spawnAdapter("accepted", {reportGateway:invalid}), "invalid_request");
  }
  for (const scenario of ["protocol", "session_close", "reject"]) {
    const child = spawnAdapter(scenario, {reportGateway:true});
    assert.equal(child.status, 0, `${scenario}: ${child.error ?? ""}${child.stderr}`);
    const outcome = JSON.parse(child.stdout);
    assert.equal(outcome.kind, "not_admitted", scenario);
    assert.ok(!("gateway" in outcome), scenario);
  }
});

// The fake gateway logs each sessions.abort request to stderr as one "ABORT <params>" line.
function abortRequests(child) {
  return child.stderr.split("\n").filter((line) => line.startsWith("ABORT ")).map((line) => JSON.parse(line.slice(6)));
}

function runAbort(scenario) {
  const child = spawnAdapter(scenario, {});
  assert.equal(child.status, 0, `${scenario}: ${child.error ?? ""}${child.stderr}`);
  const { timing, ...outcome } = JSON.parse(child.stdout);
  return { outcome, timing, aborts: abortRequests(child) };
}

const abortScenarios = ["terminal", "total"].flatMap((deadline) => ["confirmed", "unconfirmed"].map((answer) => `abort_${deadline}_${answer}`));

test("a deadline reached after acceptance aborts exactly that run once", () => {
  for (const scenario of abortScenarios) {
    assert.deepEqual(runAbort(scenario).aborts, [{key:"agent:main:hook:maraclaw:session", runId:messageId}], scenario);
  }
});

test("an abort confirmed by the pending agent response is a terminal timeout", () => {
  for (const scenario of ["abort_terminal_confirmed", "abort_total_confirmed"]) {
    const { outcome, timing } = runAbort(scenario);
    assert.deepEqual(outcome, {version:1, messageId, kind:"terminal", admission:"accepted", runId:messageId,
      status:"timeout", text:"", code:null}, scenario);
    assert.deepEqual(Object.keys(timing), ["helloOk", "accepted", "terminal"], scenario);
  }
});

test("an abort without confirmation in its window stays uncertain under the deadline code", () => {
  for (const [scenario, code] of [["abort_terminal_unconfirmed", "terminal_timeout"], ["abort_total_unconfirmed", "total_timeout"]]) {
    const { outcome, timing } = runAbort(scenario);
    assert.deepEqual(outcome, {version:1, messageId, kind:"uncertain", admission:"accepted", runId:messageId, code}, scenario);
    assert.deepEqual(Object.keys(timing), ["helloOk", "accepted"], scenario);
  }
});

test("a run that completes normally or was never accepted is not aborted", () => {
  for (const scenario of ["accepted", "slow", "cached", "terminal_error_accepted", "inflight", "reject", "admission_timeout",
    "accepted_disconnect"]) {
    const child = spawnAdapter(scenario, {});
    assert.equal(child.status, 0, `${scenario}: ${child.error ?? ""}${child.stderr}`);
    assert.deepEqual(abortRequests(child), [], scenario);
  }
  assert.deepEqual(run("admission_timeout"), {version:1, messageId, kind:"uncertain", admission:"unknown", runId:null,
    code:"admission_timeout"});
});

test("the final line reports non-decreasing adapter timing for the steps it reached", () => {
  for (const [scenario, steps] of [
    ["accepted", ["helloOk", "accepted", "terminal"]],
    ["slow", ["helloOk", "accepted", "terminal"]],
    ["cached", ["helloOk", "terminal"]],
    ["terminal_error_accepted", ["helloOk", "accepted", "terminal"]],
    ["accepted_reject", ["helloOk", "accepted"]],
    ["accepted_disconnect", ["helloOk", "accepted"]],
    ["reject", ["helloOk"]],
    ["protocol", []],
  ]) {
    const { timing } = runRaw(scenario);
    assert.deepEqual(Object.keys(timing), steps, scenario);
    const values = Object.values(timing);
    assert.deepEqual(values, [...values].sort((a, b) => a - b), `${scenario}: non-decreasing`);
  }
  const { timing } = runRaw("slow");
  assert.ok(timing.terminal - timing.accepted >= 10, "terminal is stamped when the terminal frame arrives");
});

const streamRequest = {version:2, stream:true};

function runStream(events, terminalText, { gapMs = 0, request = streamRequest } = {}) {
  const child = spawnAdapter("stream", request, {events, gapMs, terminalText});
  assert.equal(child.status, 0, child.stderr);
  const lines = child.stdout.split("\n");
  assert.equal(lines.pop(), "", "stdout ends with a newline");
  const parsed = lines.map((line) => JSON.parse(line));
  const outcome = parsed.pop();
  return { raw: child.stdout, deltas: parsed, outcome };
}

function applyDeltas(deltas) {
  return deltas.reduce((text, delta) => (delta.replace ? delta.text : text + delta.text), "");
}

const agentDelta = (delta, extra = {}, runId = messageId) =>
  ({type:"event", event:"agent", payload:{runId, stream:"assistant", data:{delta, ...extra}}});
const chatDelta = (deltaText, extra = {}, runId = messageId) =>
  ({type:"event", event:"chat", payload:{runId, state:"delta", deltaText, ...extra}});

function fixtureReplay() {
  const frames = readFileSync(fixturePath, "utf8").split("\n").filter(Boolean).map((line) => JSON.parse(line));
  const recordedRunId = frames.find((frame) => frame.id === "agent").payload.runId;
  const retarget = (frame) => JSON.parse(JSON.stringify(frame).replaceAll(recordedRunId, messageId));
  const events = frames.filter((frame) => frame.type === "event" && frame.event !== "connect.challenge").map(retarget);
  const terminal = frames.filter((frame) => frame.type === "res" && frame.id === "agent").at(-1);
  return { events, text: terminal.payload.result.payloads[0].text };
}

test("v2 stream replays the recorded turn into deltas whose concatenation is the terminal text", () => {
  const { events, text } = fixtureReplay();
  assert.ok(events.some((frame) => frame.event === "chat"), "fixture mirrors assistant text on chat frames");
  const { deltas, outcome } = runStream(events, text);
  assert.ok(deltas.length >= 1);
  assert.deepEqual(deltas.map((delta) => delta.seq), deltas.map((_, index) => index));
  for (const delta of deltas) {
    assert.deepEqual(Object.keys(delta).filter((key) => key !== "replace"), ["kind", "messageId", "seq", "text"]);
    assert.equal(delta.kind, "delta");
    assert.equal(delta.messageId, messageId);
    assert.ok(!delta.replace, "recorded turn never needs a replace");
  }
  assert.equal(applyDeltas(deltas), text);
  assert.equal(outcome.kind, "terminal");
  assert.equal(outcome.text, text);
  assert.equal(outcome.version, 1);
  assert.ok(outcome.timing.terminal >= 0);
});

test("v2 stream with spaced frames never double counts the mirrored chat deltas", () => {
  const { events, text } = fixtureReplay();
  const { deltas } = runStream(events, text, {gapMs: 1});
  assert.equal(applyDeltas(deltas), text);
});

test("a snapshot that is not a prefix extension is emitted with replace", () => {
  const events = [agentDelta("Hello"), agentDelta(" world"),
    chatDelta("Howdy there", {replace:true, message:{role:"assistant", content:[{type:"text", text:"Howdy there"}]}})];
  const { deltas, outcome } = runStream(events, "Howdy there");
  assert.equal(deltas[0].text, "Hello");
  assert.ok(deltas.at(-1).replace === true);
  assert.equal(deltas.at(-1).text, "Howdy there");
  assert.equal(applyDeltas(deltas), "Howdy there");
  assert.deepEqual(deltas.map((delta) => delta.seq), deltas.map((_, index) => index));
  assert.equal(outcome.text, "Howdy there");
  const snapshot = runStream([agentDelta("Hello", {text:"Hello"}), agentDelta("", {text:"Goodbye"})], "Goodbye");
  assert.equal(snapshot.deltas.at(-1).text, "Goodbye");
  assert.equal(snapshot.deltas.at(-1).replace, true);
  const reset = runStream([agentDelta("Hello"), chatDelta("", {replace:true, message:{content:[{type:"text", text:""}]}})], "Hello");
  assert.equal(applyDeltas(reset.deltas), "Hello", "the empty chat replace before final does not erase text");
});

test("frames a few milliseconds apart are coalesced without losing text", () => {
  const pieces = Array.from({length: 12}, (_, index) => `p${index} `);
  const { deltas, outcome } = runStream(pieces.map((piece) => agentDelta(piece)), pieces.join(""), {gapMs: 5});
  assert.ok(deltas.length >= 1 && deltas.length < pieces.length, `${deltas.length} lines for ${pieces.length} frames`);
  assert.equal(applyDeltas(deltas), pieces.join(""));
  assert.equal(outcome.text, pieces.join(""));
  const burst = runStream(pieces.map((piece) => agentDelta(piece)), pieces.join(""));
  assert.ok(burst.deltas.length <= 2, "a same-tick burst is one immediate line plus the final flush");
  assert.equal(applyDeltas(burst.deltas), pieces.join(""));
});

test("delta text stops at 1 MiB while the outcome keeps the full terminal text", () => {
  const piece = "x".repeat(100_000);
  const total = piece.repeat(12);
  const { deltas, outcome } = runStream(Array.from({length: 12}, () => agentDelta(piece)), total, {gapMs: 60});
  const written = applyDeltas(deltas);
  assert.ok(Buffer.byteLength(written) <= 1024 * 1024);
  assert.ok(Buffer.byteLength(written) > 1024 * 1024 - 2 * piece.length);
  assert.ok(total.startsWith(written));
  assert.equal(outcome.text, total);
  const multibyte = runStream([agentDelta("\u00e9".repeat(700_000))], "done");
  assert.ok(Buffer.byteLength(applyDeltas(multibyte.deltas)) <= 1024 * 1024);
  assert.ok(!applyDeltas(multibyte.deltas).includes("\uFFFD"));
});

test("events for other runs and unrelated broadcasts are ignored", () => {
  const other = "11111111-1111-4111-8111-111111111111";
  const events = [
    {type:"event", event:"health", payload:{ok:true}},
    {type:"event", event:"sessions.changed", payload:{runId:messageId}},
    agentDelta("intruder", {}, other), chatDelta("intruder", {replace:true, message:{content:"intruder"}}, other),
    {type:"event", event:"agent", payload:{runId:messageId, stream:"lifecycle", data:{phase:"start", delta:"no"}}},
    {type:"event", event:"agent", payload:{runId:messageId, stream:"usage", data:{delta:"no"}}},
    agentDelta("mine"),
  ];
  const { deltas } = runStream(events, "mine");
  assert.equal(applyDeltas(deltas), "mine");
});

test("without v2 stream:true the output is the single unchanged outcome line", () => {
  const { events, text } = fixtureReplay();
  const expected = {version:1, messageId, kind:"terminal", admission:"accepted", runId:messageId, status:"ok", text, code:null};
  for (const request of [{version:1}, {version:2, stream:false}]) {
    const { raw, deltas, outcome } = runStream(events, text, {request});
    assert.equal(deltas.length, 0);
    assert.equal(raw.split("\n").filter(Boolean).length, 1);
    const { timing, ...rest } = outcome;
    assert.deepEqual(rest, expected);
    assert.deepEqual(Object.keys(timing), ["helloOk", "accepted", "terminal"]);
  }
});

test("a version 2 request must say whether it streams", () => {
  for (const request of [{version:2}, {version:2, stream:"yes"}, {version:3, stream:true}]) {
    assertNotSubmitted(spawnAdapter("accepted", request), "invalid_request");
  }
});
