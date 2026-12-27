import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { mkdtempSync, copyFileSync, readFileSync, writeFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import test from "node:test";

const source = join(dirname(fileURLToPath(import.meta.url)), "../connectors/openclaw-dispatcher/gateway-rpc.mjs");
const messageId = "72561c0a-7b00-4ea3-a89b-37f06f93c334";
// A retry (attempt 2 or 3) of a turn the gateway refused unseen runs under its own idempotency key and run id.
const runKeyOf = (request) => (request.attempt > 1 ? `${messageId}:${request.attempt}` : messageId);
const allowlistRefusal = "Model override \"custom/qa-charlie\" is not allowed for agent \"main\" by agents.defaults.modelPolicy.allow. " +
  "Add \"custom/qa-charlie\" or \"custom/*\" to agents.defaults.modelPolicy.allow, or remove/empty the list to allow any model.";
const fixturePath = join(dirname(fileURLToPath(import.meta.url)), "fixtures/openclaw_agent_events_2026_11_1.jsonl");
const preload = `
import { readFileSync } from "node:fs";
const script = JSON.parse(readFileSync(process.env.STREAM_FILE, "utf8"));
const trace = script?.trace === true;
if (trace) process.on("exit", () => process.stderr.write("SOCKETS " + (globalThis.__sockets ?? 0) + "\\n"));
// With resume.clock the agent.wait answers move a virtual clock instead of taking the real time they ask for.
if (script?.resume?.clock === true) {
  globalThis.__skew = 0;
  const realNow = performance.now.bind(performance);
  Object.defineProperty(performance, "now", {value: () => realNow() + globalThis.__skew, configurable: true});
}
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
// The goal total deadline (950 s - 10 s) or the goal_pause deadline (30 s) fires at once.
// So does a side question's (its 300 s and 10 s to connect), and its 10 s abort window shrinks.
const goalExpiry = {goal_total_deadline:940000, goal_pause_timeout:30000, side_timeout:310000}[process.env.SCENARIO];
if (goalExpiry) {
  const realSetTimeout = globalThis.setTimeout;
  const abortWindow = process.env.SCENARIO === "side_timeout" ? 50 : 10000;
  globalThis.setTimeout = (fn, ms, ...args) => realSetTimeout(fn, ms === goalExpiry ? 5 : ms === 10000 ? abortWindow : ms, ...args);
}
class FakeSocket {
  constructor(url) {
    if (url !== "ws://127.0.0.1:18789") throw Error("wrong endpoint");
    this.listeners = {};
    this.index = globalThis.__sockets = (globalThis.__sockets ?? 0) + 1;
    if (process.env.SCENARIO === "hung_close") setInterval(() => {}, 1000);
    queueMicrotask(() => this.emit({type:"event",event:"connect.challenge"}));
  }
  addEventListener(name, fn) { this.listeners[name] = fn; }
  emit(frame) { this.listeners.message({data: JSON.stringify(frame)}); }
  close() { if (process.env.SCENARIO === "close_throws") throw new TypeError("close failed"); }
  send(raw) {
    if (process.env.SCENARIO === "connect_send_error") throw new TypeError("boom");
    const frame = JSON.parse(raw);
    if (trace) process.stderr.write("SENT " + this.index + " " + frame.method + "\\n");
    this.methods = [...(this.methods ?? []), frame.method];
    // A goal script answers from script.goal[method]: {payload} is an ok answer, {error} a refusal, {close} drops the socket
    // and a method it does not list stays unanswered. {before} and {events} are events around the answer and {closeAfter}
    // drops the socket after them; {elapse} moves the virtual clock (resume.clock) on before the events. Each such frame is
    // logged whole so a test can read what was sent.
    if (script?.goal && frame.method !== "connect" && frame.method !== "agent.wait") {
      process.stderr.write("FRAME " + JSON.stringify(frame) + "\\n");
      const spec = script.goal[frame.method];
      if (spec?.close) queueMicrotask(() => this.listeners.close(spec.close));
      else if (spec) queueMicrotask(() => {
        for (const event of spec.before ?? []) this.emit({type:"event",...event});
        this.emit({type:"res",id:frame.id,ok:spec.error === undefined,
          ...(spec.error ? {error:spec.error} : {payload:spec.payload})});
        if (spec.elapse) globalThis.__skew += spec.elapse;
        for (const event of spec.events ?? []) this.emit({type:"event",...event});
        if (spec.closeAfter) this.listeners.close(spec.closeAfter);
      });
      return;
    }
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
      const server = this.index > 1 ? script?.resume?.server : script?.server;
      queueMicrotask(() => this.emit({type:"res",id:frame.id,ok:true,payload:{type:"hello-ok",protocol,server,features:script?.features,
        auth:{scopes:["operator.read","operator.write","operator.admin"]}}}));
      return;
    }
    if (frame.method === "sessions.abort") {
      process.stderr.write("ABORT " + JSON.stringify(frame.params) + "\\n");
      if (!process.env.SCENARIO.startsWith("abort_") && !script?.resume) return;
      queueMicrotask(() => {
        this.emit({type:"res",id:frame.id,ok:true,payload:{ok:true,abortedRunId:frame.params.runId,status:"aborted"}});
        if (this.agentRequestId !== undefined && !process.env.SCENARIO.includes("_unconfirmed")) this.emit({type:"res",
          id:this.agentRequestId,ok:true,payload:{runId:process.env.MESSAGE_ID,status:"timeout",summary:"aborted",stopReason:"rpc"}});
        if (process.env.SCENARIO.endsWith("_closed")) this.listeners.close({code:1006, reason:""});
      });
      return;
    }
    // Answers come from script.resume.waits (the last one repeats); without a script the wait is refused.
    if (frame.method === "agent.wait") {
      const resume = script?.resume ?? {};
      const waits = resume.waits ?? [];
      const count = globalThis.__waits = (globalThis.__waits ?? 0) + 1;
      if (trace) process.stderr.write("WAIT " + this.index + " " + JSON.stringify(frame.params) + "\\n");
      if (resume.closeOnWait) { queueMicrotask(() => this.listeners.close({code:1006, reason:""})); return; }
      const spec = waits.length === 0 ? {error:{code:"UNAVAILABLE", message:"no answer scripted"}} : waits[Math.min(count - 1, waits.length - 1)];
      if (spec.close) { queueMicrotask(() => this.listeners.close(spec.close)); return; }
      const answer = () => {
        if (resume.clock === true) globalThis.__skew += frame.params.timeoutMs;
        this.emit({type:"res", id:frame.id, ok:spec.error === undefined, ...(spec.error ? {error:spec.error} : {payload:spec.payload})});
      };
      if (spec.delayMs) setTimeout(answer, spec.delayMs); else queueMicrotask(answer);
      return;
    }
    if (frame.method === "agent" && ["session_close", "session_timeout", "session_send_error"].includes(process.env.SCENARIO))
      process.stderr.write("agent sent");
    if (frame.method !== "agent" || JSON.stringify(this.methods) !== JSON.stringify(["connect", "sessions.create", "agent"]) ||
        frame.params.idempotencyKey !== process.env.EXPECTED_KEY ||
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
          else if (step.late) setTimeout(() => this.listeners[step.late.event](step.late.arg), 5);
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
      if (process.env.SCENARIO !== "cached") send({runId:process.env.EXPECTED_KEY,status:"accepted"});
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
            send({runId:process.env.EXPECTED_KEY,status:"ok",result:{payloads:[{text:terminalText}]}});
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
      env:{...process.env, SCENARIO:scenario, MESSAGE_ID:messageId, EXPECTED_KEY:runKeyOf(requestOverrides),
        STREAM_FILE:join(directory, "stream.json")},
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
  // The refusal of a turn whose model the guest's allowlist did not hold yet, shaped like the answer a live 2026.12.3 guest
  // gave (evidence exp-f2.out); the gateway never started the turn. Its ids are synthetic.
  {source:"live model allowlist refusal (accepted, then error without a start)", recordedRunId:"3d8a1c52-9b1e-4f6e-8f43-5a8b1d0e7c11",
    bootId:"6143ce38-93cc-4ba0-9f88-4fe810655c33", steps:[
    {"ok":true,"payload":{"runId":"3d8a1c52-9b1e-4f6e-8f43-5a8b1d0e7c11","agentId":"main","status":"accepted","acceptedAt":1796536289751}},
    {"ok":false,"payload":{"runId":"3d8a1c52-9b1e-4f6e-8f43-5a8b1d0e7c11","status":"error","summary":allowlistRefusal},"error":{"code":"UNAVAILABLE","message":allowlistRefusal}},
  ], outcome:{kind:"terminal", admission:"accepted", status:"error", text:"", code:null},
  gateway:{startSeen:false, bootId:"6143ce38-93cc-4ba0-9f88-4fe810655c33", status:"error", summary:allowlistRefusal,
    acceptedAt:1796536289751, error:{code:"UNAVAILABLE", message:allowlistRefusal}}},
];

function replayTurn({ recordedRunId, bootId, steps }, request) {
  const retarget = (step) => JSON.parse(JSON.stringify(step).replaceAll(recordedRunId, runKeyOf(request)));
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

test("a retry runs under its own idempotency key and run id while every printed outcome reports the message id", () => {
  for (const attempt of [2, 3]) {
    for (const turn of recordedTurns) {
      assert.deepEqual(replayTurn(turn, {reportGateway:true, attempt}),
        {version:1, messageId, runId:messageId, ...turn.outcome, gateway:turn.gateway}, `${turn.source}, attempt ${attempt}`);
    }
  }
});

test("attempt 1 and an absent attempt keep the message id as idempotency key and run id", () => {
  for (const turn of recordedTurns) {
    for (const request of [{}, {attempt:1}]) {
      assert.deepEqual(replayTurn(turn, {reportGateway:true, ...request}),
        {version:1, messageId, runId:messageId, ...turn.outcome, gateway:turn.gateway}, turn.source);
    }
  }
});

test("an attempt that is not an integer from 1 to 3 is conclusively not submitted", () => {
  for (const invalid of [0, 4, 1.5, "2", null, true]) assertNotSubmitted(spawnAdapter("accepted", {attempt:invalid}), "invalid_request");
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

function fixtureReplay(runId = messageId) {
  const frames = readFileSync(fixturePath, "utf8").split("\n").filter(Boolean).map((line) => JSON.parse(line));
  const recordedRunId = frames.find((frame) => frame.id === "agent").payload.runId;
  const retarget = (frame) => JSON.parse(JSON.stringify(frame).replaceAll(recordedRunId, runId));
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

test("a retry streams the live text of its own run id under the plain message id", () => {
  const { events, text } = fixtureReplay(`${messageId}:2`);
  const { deltas, outcome } = runStream(events, text, {request:{...streamRequest, attempt:2}});
  assert.ok(deltas.length >= 1);
  assert.ok(deltas.every((delta) => delta.messageId === messageId));
  assert.equal(applyDeltas(deltas), text);
  assert.equal(outcome.runId, messageId);
});

test("a version 2 request must say whether it streams", () => {
  for (const request of [{version:2}, {version:2, stream:"yes"}, {version:3, stream:true}]) {
    assertNotSubmitted(spawnAdapter("accepted", request), "invalid_request");
  }
});

// agent.wait answers of the same 2026.12.1 gateway, copied from B2-P3/DIGEST.md at the listed line; the recorded runId
// is retargeted to the turn under test.
const waitAnswers = {
  ok: {line:17, recordedRunId:"ee8ba783-d062-4d3c-ae89-dc74cf3c8b6a", payload:{"runId":"ee8ba783-d062-4d3c-ae89-dc74cf3c8b6a","status":"ok","stopReason":"stop","startedAt":1796292912493,"endedAt":1796292914855,"livenessState":"working","terminalReply":{"disposition":"visible","text":"lab4 E1 norm"}}},
  providerTimeout: {line:61, recordedRunId:"8cb6ae57-f3ad-4e67-9433-a2b208bd3c30", payload:{"runId":"8cb6ae57-f3ad-4e67-9433-a2b208bd3c30","status":"timeout","timeoutPhase":"provider","providerStarted":true,"error":"Request timed out before a response was generated: the run reached its 10s limit. Please try again, or raise the limit with `--timeout <seconds>` for `openclaw agent`, or `agents.defaults.timeoutSeconds` in your config.","startedAt":1796292923321,"endedAt":1796292934397,"livenessState":"paused","terminalReply":{"disposition":"empty"}}},
  queueWithdrawn: {line:80, recordedRunId:"b314ff84-ce8b-4da8-9d47-57d6ca7c8b7d", payload:{"runId":"b314ff84-ce8b-4da8-9d47-57d6ca7c8b7d","status":"timeout","stopReason":"timeout","timeoutPhase":"queue","providerStarted":false,"error":"Input 991efd03-8bd1-4400-b21d-a2e4d19d39c5 was withdrawn before its turn started and was not delivered. Raise --timeout and retry.","endedAt":1796292942151}},
  bare: {line:81, recordedRunId:"697b2890-1283-4715-a7a9-5427c7f29aeb", payload:{"runId":"697b2890-1283-4715-a7a9-5427c7f29aeb","status":"timeout"}},
  okWithoutText: {line:679, recordedRunId:"38203826-e4cf-4f85-8234-4a2d379614ea", payload:{"runId":"38203826-e4cf-4f85-8234-4a2d379614ea","status":"ok","startedAt":1796294114230,"endedAt":1796294119439}},
  error: {line:753, recordedRunId:"65165f79-85fd-4d2b-abbd-ff32bbac50fb", payload:{"runId":"65165f79-85fd-4d2b-abbd-ff32bbac50fb","status":"error","error":"Input completion retry conflicts with the committed input","startedAt":1796293525802,"endedAt":1796293526908}},
};

const retargeted = (recordedRunId, value, runId = messageId) => JSON.parse(JSON.stringify(value).replaceAll(recordedRunId, runId));
const sessionKey = "agent:main:hook:maraclaw:session";

// Runs the adapter against the fake with tracing and returns the outcome next to what each socket carried.
function traced(scenario, request, script) {
  const child = spawnAdapter(scenario, request, {trace:true, ...script});
  assert.equal(child.status, 0, `${scenario}: ${child.error ?? ""}${child.stderr}`);
  const lines = child.stdout.split("\n").filter(Boolean);
  const { timing, ...outcome } = JSON.parse(lines.at(-1));
  const log = child.stderr.split("\n");
  const sent = log.filter((line) => line.startsWith("SENT ")).map((line) => line.split(" ").slice(1));
  return {
    outcome, timing, deltas:lines.slice(0, -1).map((line) => JSON.parse(line)),
    sentOn:(socket) => sent.filter(([index]) => index === String(socket)).map(([, method]) => method),
    waits:log.filter((line) => line.startsWith("WAIT ")).map((line) => JSON.parse(line.slice(line.indexOf("{")))),
    sockets:Number(log.find((line) => line.startsWith("SOCKETS "))?.slice(8)),
    aborts:abortRequests(child),
    frames:log.filter((line) => line.startsWith("FRAME ")).map((line) => JSON.parse(line.slice(6))),
  };
}

// The first socket carries the recorded start of `turn` and then drops; the adapter reconnects and asks agent.wait.
function settle(turn, answers, { request = {reportGateway:true}, steps = turn.steps.slice(0, 2),
  drop = [{close:{code:1006, reason:""}}], server = {version:"2026.12.1", bootId:turn.bootId}, resume = {} } = {}) {
  return traced("replay", request, {server, steps:[...steps, ...drop].map((step) => retargeted(turn.recordedRunId, step, runKeyOf(request))),
    resume:{server:{version:"2026.12.1", bootId:turn.bootId},
      waits:answers.map(({ recordedRunId, payload, ...rest }) => ({...rest, payload:retargeted(recordedRunId, payload, runKeyOf(request))})),
      ...resume}});
}

const lostGateway = {startSeen:true, bootId, status:"accepted", acceptedAt:1796292911656, close:{code:1006, reason:""}};
const uncertainAfterLoss = (code, gateway) => ({version:1, messageId, kind:"uncertain", admission:"accepted", runId:messageId, code, gateway});

test("a socket lost after acceptance is settled by agent.wait on one new connection and the agent request is not sent again", () => {
  const run = settle(recordedTurns[0], [waitAnswers.ok]);
  assert.deepEqual(run.outcome, {version:1, messageId, kind:"terminal", admission:"accepted", runId:messageId, status:"ok",
    text:"lab4 E1 norm", code:null, gateway:{startSeen:true, bootId, status:"ok", stopReason:"stop", acceptedAt:1796292911656,
    close:{code:1006, reason:""}, reconciled:true}});
  assert.deepEqual(Object.keys(run.timing), ["helloOk", "accepted", "terminal"]);
  assert.deepEqual(run.sentOn(1), ["connect", "sessions.create", "agent"]);
  assert.deepEqual(run.sentOn(2), ["connect", "agent.wait"]);
  assert.deepEqual(run.waits, [{runId:messageId, timeoutMs:20000}]);
  assert.equal(run.sockets, 2);
  const plain = settle(recordedTurns[0], [waitAnswers.ok], {request:{}});
  assert.deepEqual(plain.outcome, {version:1, messageId, kind:"terminal", admission:"accepted", runId:messageId, status:"ok",
    text:"lab4 E1 norm", code:null});
});

test("a retry settled by agent.wait asks for the gateway's own run id and still reports the message id", () => {
  const run = settle(recordedTurns[0], [waitAnswers.ok], {request:{reportGateway:true, attempt:2}});
  assert.deepEqual(run.waits, [{runId:`${messageId}:2`, timeoutMs:20000}]);
  assert.deepEqual(run.sentOn(2), ["connect", "agent.wait"]);
  assert.equal(run.outcome.kind, "terminal");
  assert.equal(run.outcome.runId, messageId);
  assert.equal(run.outcome.text, "lab4 E1 norm");
});

test("a provider timeout or a queue withdrawal answered with an end is a terminal timeout without text", () => {
  const provider = settle(recordedTurns[1], [waitAnswers.providerTimeout]);
  assert.deepEqual(provider.outcome, {version:1, messageId, kind:"terminal", admission:"accepted", runId:messageId,
    status:"timeout", text:"", code:null, gateway:{startSeen:true, bootId, status:"timeout", timeoutPhase:"provider",
    providerStarted:true, error:{message:waitAnswers.providerTimeout.payload.error}, acceptedAt:1796292922992,
    close:{code:1006, reason:""}, reconciled:true}});
  const queued = settle(recordedTurns[2], [waitAnswers.queueWithdrawn]);
  assert.deepEqual(queued.outcome, {version:1, messageId, kind:"terminal", admission:"accepted", runId:messageId,
    status:"timeout", text:"", code:null, gateway:{startSeen:false, bootId, status:"timeout", stopReason:"timeout",
    timeoutPhase:"queue", providerStarted:false, error:{message:waitAnswers.queueWithdrawn.payload.error},
    acceptedAt:1796292937116, close:{code:1006, reason:""}, reconciled:true}});
});

test("no agent.wait is sent after a restart: another or missing bootId, a 1012 close or the adapter's own abort", () => {
  const turn = recordedTurns[0];
  const changed = settle(turn, [waitAnswers.ok], {resume:{server:{version:"2026.12.1", bootId:recordedTurns[6].bootId}}});
  assert.deepEqual(changed.outcome, uncertainAfterLoss("socket_closed", lostGateway));
  assert.deepEqual(changed.sentOn(2), ["connect"]);
  assert.deepEqual(changed.waits, []);
  const unknownBoot = settle(turn, [waitAnswers.ok], {server:{version:"2026.12.1"}});
  assert.deepEqual(unknownBoot.outcome, uncertainAfterLoss("socket_closed", {startSeen:true, status:"accepted",
    acceptedAt:1796292911656, close:{code:1006, reason:""}}));
  assert.equal(unknownBoot.sockets, 1);
  const restarting = settle(turn, [waitAnswers.ok], {drop:[{close:{code:1012, reason:"service restart"}}]});
  assert.deepEqual(restarting.outcome, uncertainAfterLoss("socket_closed", {...lostGateway,
    close:{code:1012, reason:"service restart"}}));
  assert.equal(restarting.sockets, 1);
  const aborted = traced("abort_terminal_unconfirmed_closed", {}, {server:{version:"2026.12.1", bootId}});
  assert.deepEqual(aborted.outcome, {version:1, messageId, kind:"uncertain", admission:"accepted", runId:messageId,
    code:"socket_closed"});
  assert.deepEqual(aborted.aborts, [{key:sessionKey, runId:messageId}]);
  assert.equal(aborted.sockets, 1);
  assert.deepEqual(aborted.waits, []);
});

test("bare agent.wait timeouts end uncertain at the deadline after one abort, each wait inside the remaining budget", () => {
  const run = settle(recordedTurns[0], [waitAnswers.bare], {resume:{clock:true}});
  assert.deepEqual(run.outcome, uncertainAfterLoss("terminal_timeout", lostGateway));
  const slices = run.waits.map((wait) => wait.timeoutMs);
  assert.ok(run.waits.every((wait) => wait.runId === messageId));
  assert.ok(slices.length > 40 && slices.every((ms) => ms > 0 && ms <= 20000), slices.join(","));
  assert.ok(slices.at(-1) < 20000, "the last wait is cut to what is left");
  const total = slices.reduce((sum, ms) => sum + ms, 0);
  assert.ok(total <= 930000 && total > 929000, `${total} ms asked of the gateway`);
  assert.deepEqual(run.sentOn(2), ["connect", ...slices.map(() => "agent.wait"), "sessions.abort"]);
  assert.deepEqual(run.aborts, [{key:sessionKey, runId:messageId}]);
});

test("an ok answer without a visible reply, or an error answer, leaves the turn uncertain and live text is not published", () => {
  const request = {version:2, stream:true, reportGateway:true};
  const turn = recordedTurns[0];
  const steps = [...turn.steps.slice(0, 2), agentDelta("partial text")];
  for (const answer of [waitAnswers.okWithoutText, waitAnswers.error]) {
    const run = settle(turn, [answer], {request, steps});
    assert.deepEqual(run.outcome, uncertainAfterLoss("socket_closed", lostGateway), `line ${answer.line}`);
    assert.equal(applyDeltas(run.deltas), "partial text", "the live text only streamed");
    assert.equal(run.waits.length, 1, `line ${answer.line}: an answer with an end is final`);
    assert.deepEqual(run.aborts, []);
  }
  const settled = settle(turn, [waitAnswers.ok], {request, steps});
  assert.equal(settled.outcome.text, "lab4 E1 norm");
});

test("an in_flight answer ends the call at once as uncertain: no agent.wait, no abort, one socket", () => {
  const ok = {...waitAnswers.ok, payload:retargeted(waitAnswers.ok.recordedRunId, waitAnswers.ok.payload)};
  const run = traced("inflight", {reportGateway:true}, {server:{version:"2026.12.1", bootId}, resume:{waits:[ok]}});
  assert.deepEqual(run.outcome, {version:1, messageId, kind:"uncertain", admission:"accepted", runId:messageId,
    code:"in_flight", gateway:{startSeen:false, bootId, status:"in_flight"}});
  assert.deepEqual(run.sentOn(1), ["connect", "sessions.create", "agent"]);
  assert.equal(run.sockets, 1);
  assert.deepEqual(run.aborts, []);
});

test("a late error or close on the replaced socket does not end the outcome", () => {
  const late = [{close:{code:1006, reason:""}}, {late:{event:"error", arg:{}}}, {late:{event:"close", arg:{code:1006, reason:""}}}];
  const run = settle(recordedTurns[0], [{...waitAnswers.ok, delayMs:40}], {drop:late});
  assert.equal(run.outcome.kind, "terminal");
  assert.equal(run.outcome.text, "lab4 E1 norm");
  assert.equal(run.sockets, 2);
});

test("the reconnect happens at most once", () => {
  const run = settle(recordedTurns[0], [waitAnswers.ok], {resume:{closeOnWait:true}});
  assert.deepEqual(run.outcome, uncertainAfterLoss("socket_closed", lostGateway));
  assert.deepEqual(run.sentOn(2), ["connect", "agent.wait"]);
  assert.equal(run.sockets, 2);
});

// A fake 2026.12.7 gateway for goal starts and pauses: script.goal lists its answer per method, and the frames the adapter
// sent come back whole in `frames`.
const goalCapability = "session-goal-start-v1";
const goalServer = {version:"2026.12.7", bootId};
const goalRefusal = (message, details) => ({error:{code:"UNAVAILABLE", message, ...(details ? {details} : {})}});
const goalTerminal = (text = "first goal reply", runId = messageId) =>
  ({runId, status:"ok", startedAt:1, endedAt:2, terminalReply:{disposition:"visible", text}});
const methodsOf = (run) => run.frames.map((frame) => frame.method);

function goalTurn(request = {}, { goalAnswers = {}, waits, features = {capabilities:[goalCapability]}, scenario = "goal" } = {}) {
  const key = runKeyOf(request);
  return traced(scenario, {goal:true, ...request}, {server:goalServer, features, goal:{
    "sessions.create":{payload:{ok:true, key:sessionKey, sessionId:"s-1"}},
    "chat.send":{payload:{operationId:"op-1", action:"start", sessionId:"s-1", goalId:"g-1", status:"started", runId:key}},
    ...goalAnswers}, resume:{server:goalServer, waits:waits ?? [{payload:goalTerminal("first goal reply", key)}]}});
}

test("a goal request pins the model on the session, sends chat.send with the goal intent and never an agent request", () => {
  const before = Date.now();
  const run = goalTurn();
  assert.deepEqual(run.outcome, {version:1, messageId, kind:"terminal", admission:"accepted", runId:messageId, status:"ok",
    text:"first goal reply", code:null});
  assert.deepEqual(Object.keys(run.timing), ["helloOk", "accepted", "terminal"]);
  assert.deepEqual(run.sentOn(1), ["connect", "sessions.create", "chat.send", "agent.wait"]);
  assert.deepEqual(methodsOf(run), ["sessions.create", "chat.send"]);
  const [create, send] = run.frames;
  assert.deepEqual(create.params, {key:sessionKey, idempotencyKey:`${messageId}:session`, model:"provider/model/sub"});
  const { intent: { issuedAtMs, ...intent }, ...params } = send.params;
  assert.deepEqual(params, {sessionKey, message:"hello", idempotencyKey:messageId});
  assert.deepEqual(intent, {kind:"session-goal-start", version:1});
  assert.ok(Number.isInteger(issuedAtMs) && issuedAtMs >= before && issuedAtMs <= Date.now(), `${issuedAtMs} issued at`);
  assert.deepEqual(run.waits, [{runId:messageId, timeoutMs:20000}]);
  assert.equal(run.sockets, 1);
  assert.deepEqual(run.aborts, []);
  assert.deepEqual(goalTurn({modelRef:null}).frames[0].params, {key:sessionKey, idempotencyKey:`${messageId}:session`});
  const retry = goalTurn({attempt:2});
  assert.equal(retry.frames[0].params.idempotencyKey, `${messageId}:session`);
  assert.equal(retry.frames[1].params.idempotencyKey, `${messageId}:2`);
  assert.deepEqual(retry.waits, [{runId:`${messageId}:2`, timeoutMs:20000}]);
  assert.equal(retry.outcome.runId, messageId);
});

test("a gateway without the goal capability refuses a goal start before any session or chat.send frame", () => {
  for (const features of [{capabilities:[]}, {capabilities:["other-capability"]}, {}, null]) {
    const run = goalTurn({}, {features});
    assert.deepEqual(run.outcome, {version:1, messageId, kind:"not_admitted", admission:"rejected", code:"goal_unsupported"},
      JSON.stringify(features));
    assert.deepEqual(run.sentOn(1), ["connect"]);
    assert.deepEqual(run.frames, []);
    assert.deepEqual(Object.keys(run.timing), ["helloOk"]);
  }
});

test("a refused sessions.create ends a goal start as session_rejected where a turn would carry on", () => {
  const run = goalTurn({}, {goalAnswers:{"sessions.create":goalRefusal("model not allowed")}});
  assert.deepEqual(run.outcome, {version:1, messageId, kind:"not_admitted", admission:"rejected", code:"session_rejected"});
  assert.deepEqual(run.sentOn(1), ["connect", "sessions.create"]);
  assert.deepEqual(methodsOf(run), ["sessions.create"]);
});

test("a goal start the gateway refuses is not admitted under the code of its reason", () => {
  for (const [answer, code] of [
    [goalRefusal("session is busy", {reason:"goal-session-busy"}), "goal_busy"],
    [goalRefusal("goal already exists for this session"), "goal_exists"],
    [goalRefusal("unexpected property extraSystemPrompt"), "goal_rejected"],
    [{error:{code:"UNAVAILABLE"}}, "goal_rejected"],
  ]) {
    const run = goalTurn({}, {goalAnswers:{"chat.send":answer}});
    assert.deepEqual(run.outcome, {version:1, messageId, kind:"not_admitted", admission:"rejected", code}, code);
    assert.deepEqual(run.sentOn(1), ["connect", "sessions.create", "chat.send"], code);
    assert.deepEqual(Object.keys(run.timing), ["helloOk"], code);
  }
});

test("a chat.send answer that is not the started goal of this run is uncertain and is not waited on", () => {
  const ack = {operationId:"op-1", action:"start", sessionId:"s-1", goalId:"g-1", status:"started", runId:messageId};
  for (const payload of [{...ack, runId:"wrong"}, {...ack, status:"replaced"}, {...ack, goalId:undefined}, {}]) {
    const run = goalTurn({}, {goalAnswers:{"chat.send":{payload}}});
    assert.deepEqual(run.outcome, {version:1, messageId, kind:"uncertain", admission:"unknown", runId:null,
      code:"invalid_agent_response"}, JSON.stringify(payload));
    assert.deepEqual(run.waits, []);
    assert.deepEqual(run.aborts, []);
  }
});

test("a goal objective the gateway would run as /new or /reset is sent behind U+200B and any other text untouched", () => {
  for (const [message, sent] of [["/reset x", "\u200b/reset x"], ["/NEW", "\u200b/NEW"], [" /new please", "\u200b /new please"],
    ["/status", "/status"], ["write the weekly report", "write the weekly report"]]) {
    assert.equal(goalTurn({message}).frames[1].params.message, sent, JSON.stringify(message));
  }
});

test("goal must be a boolean and a goal start refuses the identity prompt, while goal false stays a plain turn", () => {
  for (const request of [{goal:"yes"}, {goal:1}, {goal:null}, {goal:true, extraSystemPrompt:"keep your persona"}]) {
    const child = spawnAdapter("accepted", request);
    assertNotSubmitted(child, "invalid_request");
    assert.match(child.stderr, /invalid request/);
  }
  const prompted = spawnAdapter("prompt", {goal:false, extraSystemPrompt:"keep your persona"});
  assert.equal(prompted.status, 0, prompted.stderr);
  assert.equal(JSON.parse(prompted.stdout).text, "keep your persona");
  assert.deepEqual(run("accepted"), {version:1, messageId, kind:"terminal", admission:"accepted", runId:messageId, status:"ok",
    text:"first\nsecond", code:null});
});

test("a goal's first run is waited on in slices until the gateway names its end", () => {
  const bare = {payload:{runId:messageId, status:"timeout"}};
  const run = goalTurn({}, {waits:[bare, bare, {payload:goalTerminal("done")}]});
  assert.equal(run.outcome.kind, "terminal");
  assert.equal(run.outcome.text, "done");
  assert.deepEqual(run.waits, Array.from({length:3}, () => ({runId:messageId, timeoutMs:20000})));
  assert.deepEqual(run.sentOn(1), ["connect", "sessions.create", "chat.send", "agent.wait", "agent.wait", "agent.wait"]);
  assert.deepEqual(run.aborts, []);
});

test("the total deadline reports an uncertain goal start without aborting its first run", () => {
  const run = goalTurn({}, {scenario:"goal_total_deadline", waits:[{delayMs:600000, payload:goalTerminal()}]});
  assert.deepEqual(run.outcome, {version:1, messageId, kind:"uncertain", admission:"accepted", runId:messageId, code:"total_timeout"});
  assert.deepEqual(Object.keys(run.timing), ["helloOk", "accepted"]);
  assert.deepEqual(run.sentOn(1), ["connect", "sessions.create", "chat.send", "agent.wait"]);
  assert.deepEqual(methodsOf(run), ["sessions.create", "chat.send"]);
  assert.deepEqual(run.aborts, []);
});

test("a goal socket lost during its first run reconnects once and sends only connect and agent.wait", () => {
  const run = goalTurn({}, {waits:[{close:{code:1006, reason:""}}, {payload:goalTerminal()}]});
  assert.deepEqual(run.outcome, {version:1, messageId, kind:"terminal", admission:"accepted", runId:messageId, status:"ok",
    text:"first goal reply", code:null});
  assert.deepEqual(run.sentOn(1), ["connect", "sessions.create", "chat.send", "agent.wait"]);
  assert.deepEqual(run.sentOn(2), ["connect", "agent.wait"]);
  assert.deepEqual(methodsOf(run), ["sessions.create", "chat.send"]);
  assert.equal(run.sockets, 2);
  assert.deepEqual(run.aborts, []);
});

const control = (result, status, code) => ({version:1, kind:"goal_control", messageId, result, status, code});
const described = (goal) => ({"sessions.describe":{payload:{session:{key:sessionKey, ...(goal === undefined ? {} : {goal})}}}});
const activeGoal = described({id:"g-1", status:"active"});

// A pause request carries no message, timeout or model.
function goalPause(answers, { request = {}, scenario = "goal_pause" } = {}) {
  return traced(scenario, {op:"goal_pause", note:"engine budget reached", message:undefined, modelRef:undefined,
    timeoutSeconds:undefined, ...request}, {server:goalServer, goal:answers});
}

test("goal_pause reports a session without a goal or with a goal that is not active, and sends no update", () => {
  for (const goal of [undefined, null]) {
    const run = goalPause(described(goal));
    assert.deepEqual(run.outcome, control("no_goal", null, null));
    assert.deepEqual(Object.keys(run.outcome), ["version", "kind", "messageId", "result", "status", "code"]);
    assert.equal(run.timing, undefined);
    assert.deepEqual(run.sentOn(1), ["connect", "sessions.describe"]);
    assert.deepEqual(run.frames.map(({ method, params }) => ({method, params})), [{method:"sessions.describe", params:{key:sessionKey}}]);
  }
  for (const status of ["paused", "blocked", "usage_limited", "budget_limited", "complete"]) {
    const run = goalPause(described({id:"g-1", status}));
    assert.deepEqual(run.outcome, control("not_active", status, null), status);
    assert.deepEqual(methodsOf(run), ["sessions.describe"], status);
  }
});

test("goal_pause reports a session key the gateway does not know (a null session) as no_goal, and sends no update", () => {
  const run = goalPause({"sessions.describe":{payload:{session:null}}});
  assert.deepEqual(run.outcome, control("no_goal", null, null));
  assert.deepEqual(methodsOf(run), ["sessions.describe"]);
});

test("goal_pause pauses an active goal with the message id as operation id and leaves an empty note out", () => {
  const before = Date.now();
  const run = goalPause({...activeGoal, "sessions.goal.update":{payload:{ok:true}}});
  assert.deepEqual(run.outcome, control("paused", "paused", null));
  assert.deepEqual(run.sentOn(1), ["connect", "sessions.describe", "sessions.goal.update"]);
  const { issuedAtMs, ...params } = run.frames[1].params;
  assert.deepEqual(params, {action:"pause", sessionKey, goalId:"g-1", operationId:messageId, note:"engine budget reached"});
  assert.ok(Number.isInteger(issuedAtMs) && issuedAtMs >= before && issuedAtMs <= Date.now(), `${issuedAtMs} issued at`);
  const bare = goalPause({...activeGoal, "sessions.goal.update":{payload:{ok:true}}}, {request:{note:""}});
  assert.deepEqual(bare.outcome, control("paused", "paused", null));
  assert.ok(!("note" in bare.frames[1].params));
});

test("goal_pause fails with a code on a refusal, an unreadable answer, a lost socket or a missed deadline", () => {
  for (const [answers, scenario, code, methods] of [
    [{...activeGoal, "sessions.goal.update":goalRefusal("goal changed")}, "goal_pause", "update_rejected", ["sessions.describe", "sessions.goal.update"]],
    [{...activeGoal, "sessions.goal.update":{close:{code:1006, reason:""}}}, "goal_pause", "socket_closed", ["sessions.describe", "sessions.goal.update"]],
    [activeGoal, "goal_pause_timeout", "total_timeout", ["sessions.describe", "sessions.goal.update"]],
    [{}, "goal_pause_timeout", "total_timeout", ["sessions.describe"]],
    [{"sessions.describe":goalRefusal("no such session")}, "goal_pause", "describe_rejected", ["sessions.describe"]],
    [{"sessions.describe":{payload:{}}}, "goal_pause", "describe_invalid", ["sessions.describe"]],
    [{"sessions.describe":{payload:{session:"gone"}}}, "goal_pause", "describe_invalid", ["sessions.describe"]],
    [{"sessions.describe":{payload:{session:[]}}}, "goal_pause", "describe_invalid", ["sessions.describe"]],
    [{"sessions.describe":{payload:{session:{goal:{status:"active"}}}}}, "goal_pause", "describe_invalid", ["sessions.describe"]],
    [{"sessions.describe":{payload:{session:{goal:"active"}}}}, "goal_pause", "describe_invalid", ["sessions.describe"]],
    [{}, "protocol", "connect_rejected", []],
  ]) {
    const run = goalPause(answers, {scenario});
    assert.deepEqual(run.outcome, control("failed", null, code), `${scenario}: ${code}`);
    assert.deepEqual(methodsOf(run), methods, `${scenario}: ${code}`);
  }
});

test("an invalid or tokenless goal_pause request fails as a goal_control line without opening a socket", () => {
  const base = {op:"goal_pause", note:"", message:undefined, modelRef:undefined, timeoutSeconds:undefined};
  for (const invalid of [{sessionKey:""}, {sessionKey:5}, {sessionKey:undefined}, {note:undefined}, {note:null}, {version:2}]) {
    const child = spawnAdapter("goal_pause", {...base, ...invalid});
    assert.equal(child.status, 0, `${JSON.stringify(invalid)}: ${child.error ?? ""}${child.stderr}`);
    assert.equal(child.stdout, `${JSON.stringify(control("failed", null, "invalid_request"))}\n`, JSON.stringify(invalid));
    assert.match(child.stderr, /invalid request/);
  }
  const tokenless = spawnAdapter("goal_pause", base, null, null);
  assert.equal(tokenless.status, 0, tokenless.stderr);
  assert.equal(tokenless.stdout, `${JSON.stringify(control("failed", null, "missing_gateway_token"))}\n`);
});

const answerLine = (result, text, code) => ({version:1, kind:"side_answer", messageId, result, text, code});
const sideServer = {bootId:"boot-1", version:"2026.12.18"};
// OpenClaw 2026.12.21's words when the chat leaves no room for a side question.
const chatTooLarge = "This chat is too large for the side question. Run /compact in the source chat, then ask again.";
const sideStarted = {payload:{runId:messageId, status:"started"}};
const sideResult = (payload) => ({event:"chat.side_result", payload:{kind:"btw", runId:messageId, question:"why?", ...payload}});
const chatEnd = (state, payload = {}) => ({event:"chat", payload:{runId:messageId, state, ...payload}});

// A side question carries `question`, never `message` or a model, so an adapter that does not know it refuses the request.
function sideQuestion(answers, { request = {}, scenario = "side_question", server = sideServer } = {}) {
  return traced(scenario, {op:"side_question", question:"why?", message:undefined, modelRef:undefined, timeoutSeconds:300,
    ...request}, {server, goal:answers, resume:{clock:true}});
}

test("side_question sends one /btw message under the message id and prints the answer", () => {
  const run = sideQuestion({"chat.send":{...sideStarted, events:[sideResult({text:"Because."}), chatEnd("final")]}});
  assert.deepEqual(run.outcome, answerLine("answered", "Because.", null));
  assert.deepEqual(Object.keys(run.outcome), ["version", "kind", "messageId", "result", "text", "code"]);
  assert.equal(run.timing, undefined);
  assert.deepEqual(run.sentOn(1), ["connect", "chat.send"]);
  assert.deepEqual(run.frames[0].params, {sessionKey, message:"/btw why?", idempotencyKey:messageId, timeoutMs:300000});
});

test("side_question hides every slash that starts a word from the gateway's directive parser", () => {
  const question = "/model x/y or a/b?\n/think high  /status\thttp://x/y /";
  const run = sideQuestion({"chat.send":{...sideStarted, events:[sideResult({text:"ok"})]}}, {request:{question}});
  assert.equal(run.frames[0].params.message,
    "/btw \u200b/model x/y or a/b?\n\u200b/think high  \u200b/status\thttp://x/y \u200b/");
});

test("side_question drops the control characters the gateway deletes before it reads directives", () => {
  const question = "\u0001/model x/y\u007f \u0008/think\u001f high\u000b/exec\u000c\t/status\n\u000e/elevated on";
  const run = sideQuestion({"chat.send":{...sideStarted, events:[sideResult({text:"ok"})]}}, {request:{question}});
  assert.equal(run.frames[0].params.message,
    "/btw \u200b/model x/y \u200b/think high/exec\t\u200b/status\n\u200b/elevated on");
});

test("side_question ignores another run's events and accepts an answer that overtakes its ack", () => {
  const other = {runId:"other", text:"not mine"};
  const run = sideQuestion({"chat.send":{...sideStarted, events:[sideResult(other), chatEnd("final", {runId:"other"}),
    {event:"tick", payload:{}}, sideResult({text:"mine"})]}});
  assert.deepEqual(run.outcome, answerLine("answered", "mine", null));
  const early = sideQuestion({"chat.send":{before:[sideResult({text:"early"})], ...sideStarted}});
  assert.deepEqual(early.outcome, answerLine("answered", "early", null));
});

test("side_question refuses a gateway older than 2026.12.18 before it sends anything", () => {
  for (const version of ["2026.12.17", "2026.11.30", "2025.12.31", "dev", "", undefined]) {
    const run = sideQuestion({}, {server:{bootId:"boot-1", version}});
    assert.deepEqual(run.outcome, answerLine("failed", "", "gateway_outdated"), String(version));
    assert.deepEqual(run.sentOn(1), ["connect"], String(version));
  }
  for (const version of ["2026.12.18", "2026.12.18-1", "2026.12.19", "2027.1.0"]) {
    const run = sideQuestion({"chat.send":{...sideStarted, events:[sideResult({text:"ok"})]}}, {server:{bootId:"boot-1", version}});
    assert.equal(run.outcome.result, "answered", version);
  }
});

test("side_question fails with a code on a refusal, an empty or missing answer or a lost socket", () => {
  for (const [spec, code, text] of [
    [{error:{code:"INVALID_REQUEST", message:"unknown session"}}, "side_rejected", "unknown session"],
    [{payload:{runId:messageId, status:"ok"}}, "invalid_side_response", ""],
    [{payload:{runId:"other", status:"started"}}, "invalid_side_response", ""],
    [{...sideStarted, events:[sideResult({text:"nothing is saved", isError:true})]}, "side_failed", "nothing is saved"],
    [{...sideStarted, events:[sideResult({text:chatTooLarge, isError:true})]}, "side_chat_too_large", chatTooLarge],
    [{...sideStarted, events:[sideResult({text:"  "})]}, "side_empty", ""],
    [{...sideStarted, events:[sideResult({})]}, "side_empty", ""],
    [{...sideStarted, events:[chatEnd("final")]}, "side_unanswered", ""],
    [{...sideStarted, events:[chatEnd("error", {errorMessage:"no key"})]}, "side_unanswered", "no key"],
    [{...sideStarted, events:[chatEnd("aborted")]}, "side_unanswered", ""],
    [{close:{code:1006, reason:""}}, "socket_closed", ""],
    [{...sideStarted, closeAfter:{code:1012, reason:"restart"}}, "socket_closed", ""],
  ]) {
    const run = sideQuestion({"chat.send":spec});
    assert.deepEqual(run.outcome, answerLine("failed", text, code), JSON.stringify(spec));
    assert.deepEqual(run.sentOn(1), ["connect", "chat.send"], JSON.stringify(spec));
    assert.equal(run.sockets, 1);
  }
  assert.deepEqual(sideQuestion({}, {scenario:"protocol"}).outcome, answerLine("failed", "", "connect_rejected"));
});

test("side_question reports the gateway's own timeout, which is worded like any failure, as a timeout", () => {
  const failed = sideResult({text:"Couldn't answer.", isError:true});
  for (const [elapse, code] of [[299000, "side_failed"], [300000, "total_timeout"]]) {
    const run = sideQuestion({"chat.send":{...sideStarted, elapse, events:[failed]}});
    assert.deepEqual(run.outcome, answerLine("failed", "Couldn't answer.", code), String(elapse));
  }
  const late = sideQuestion({"chat.send":{...sideStarted, elapse:300000, events:[sideResult({text:"just in time"})]}});
  assert.deepEqual(late.outcome, answerLine("answered", "just in time", null));
});

test("a side_question past its deadline aborts that run only, once, and fails", () => {
  for (const answers of [
    {"chat.send":sideStarted, "chat.abort":{payload:{ok:true}, before:[chatEnd("aborted")]}},
    {"chat.send":sideStarted, "chat.abort":{error:{code:"UNAVAILABLE", message:"gone"}}},
    {"chat.send":sideStarted},
  ]) {
    const run = sideQuestion(answers, {scenario:"side_timeout"});
    assert.deepEqual(run.outcome, answerLine("failed", "", "total_timeout"));
    assert.deepEqual(methodsOf(run), ["chat.send", "chat.abort"]);
    assert.deepEqual(run.frames[1].params, {sessionKey, runId:messageId});
  }
});

test("an invalid or tokenless side_question fails as a side_answer line without opening a socket", () => {
  const base = {op:"side_question", question:"why?", message:undefined, modelRef:undefined, timeoutSeconds:300};
  for (const invalid of [{sessionKey:""}, {sessionKey:undefined}, {question:""}, {question:5}, {question:undefined},
    {timeoutSeconds:0}, {timeoutSeconds:1.5}, {timeoutSeconds:undefined}, {version:2}]) {
    const child = spawnAdapter("side_question", {...base, ...invalid});
    assert.equal(child.status, 0, `${JSON.stringify(invalid)}: ${child.error ?? ""}${child.stderr}`);
    assert.equal(child.stdout, `${JSON.stringify(answerLine("failed", "", "invalid_request"))}\n`, JSON.stringify(invalid));
  }
  const tokenless = spawnAdapter("side_question", base, null, null);
  assert.equal(tokenless.stdout, `${JSON.stringify(answerLine("failed", "", "missing_gateway_token"))}\n`);
});
