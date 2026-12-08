import assert = require('node:assert/strict');
import childProcess = require('node:child_process');
import path = require('node:path');
import nodeTest = require('node:test');

const { spawnSync } = childProcess;
const { test } = nodeTest;
const preload = path.join(__dirname, 'fixtures/fetch.js');
const entrypoint = path.join(__dirname, '../src/bridge.js');
const token = 'fake:zalo.Bot-fixture_token';
const identify = { action: 'identify', token };
const send = { action: 'send', token, chat_id: '00Private.chat_9', text: ' Xin chào 🌱\n' };

type Fixture = {
  readonly status?: number;
  readonly body?: string;
  readonly mode?: 'network-error' | 'stalled-body';
};

function expectCli(input: string | Buffer, expectedReply: object, expectedRequests: readonly object[], fixture: Fixture) {
  const child = spawnSync(process.execPath, ['--require', preload, entrypoint], {
    input,
    stdio: ['pipe', 'pipe', 'pipe', 'pipe'],
    encoding: 'utf8',
    timeout: 12_000,
    env: {
      ...process.env,
      NODE_OPTIONS: undefined,
      ZALO_BOT_LANG: undefined,
      FIXTURE_MODE: fixture.mode,
      FIXTURE_STATUS: String(fixture.status ?? 200),
      FIXTURE_BODY: fixture.body,
    },
  });
  assert.ifError(child.error);
  assert.equal(child.signal, null);
  assert.equal(child.status, 0);
  assert.equal(child.stderr, '');
  assert.equal(child.stdout, `${JSON.stringify(expectedReply)}\n`);
  const trace = child.output[3];
  assert.ok(typeof trace === 'string');
  const observed: unknown[] = trace === '' ? [] : trace.trimEnd().split('\n').map((line): unknown => JSON.parse(line));
  assert.deepEqual(observed, expectedRequests);
}

function expectedPost(endpoint: 'getMe' | 'sendMessage', body: object) {
  return {
    url: `https://bot-api.zaloplatforms.com/bot${token}/${endpoint}`,
    method: 'POST',
    redirect: 'error',
    contentType: 'application/json',
    body: JSON.stringify(body),
  };
}

void test('getMe accepts an account ID without is_bot on the official origin', () => {
  expectCli(JSON.stringify(identify), { ok: true, id: '001.Bot_acct-99' }, [expectedPost('getMe', {})], {
    body: JSON.stringify({ ok: true, result: { id: '001.Bot_acct-99', display_name: 'Trợ lý' } }),
  });
});

void test('sendMessage posts plain text up to 2,000 Unicode code points and returns its provider receipt', () => {
  const text = ` ${'🌱'.repeat(1_998)}\n`;
  const frame = JSON.stringify({ ...send, text }).replaceAll('🌱', '\\ud83c\\udf31');
  expectCli(frame, { ok: true, id: '000provider_42' }, [expectedPost('sendMessage', { chat_id: send.chat_id, text })], {
    body: JSON.stringify({ ok: true, result: { message_id: '000provider_42' } }),
  });
});

for (const [name, input] of [
  ['path characters in token', JSON.stringify({ ...identify, token: 'fake/other' })],
  ['injected origin', JSON.stringify({ ...identify, baseUrl: 'https://invalid.example' })],
  ['numeric chat ID', JSON.stringify({ ...send, chat_id: 42 })],
  ['blank text', JSON.stringify({ ...send, text: ' \t\n' })],
  ['too many code points', JSON.stringify({ ...send, text: '🌱'.repeat(2_001) })],
  ['multiple frames', `${JSON.stringify(identify)}\n${JSON.stringify(identify)}`],
  ['invalid UTF-8', Buffer.concat([Buffer.from(JSON.stringify(identify)), Buffer.from([0xff])])],
  ['unbounded frame padding', `${JSON.stringify(identify)}${' '.repeat(32 * 1024)}`],
] as const) {
  void test(`refuses ${name} before provider access`, () => {
    expectCli(input, { ok: false, code: 'invalid_request' }, [], {});
  });
}

for (const [name, fixture, code] of [
  ['HTTP 200 business rejection even with an ID', {
    body: JSON.stringify({ ok: false, result: { message_id: 'looks-valid' }, description: `raw ${token}` }),
  }, 'provider_rejected'],
  ['HTTP 200 missing ok flag', { body: '{"result":{"message_id":"looks-valid"}}' }, 'invalid_response'],
  ['HTTP 200 acknowledgment with no message ID', { body: '{"ok":true,"result":{}}' }, 'invalid_response'],
  ['numeric message ID', { body: '{"ok":true,"result":{"message_id":123}}' }, 'invalid_response'],
  ['synthetic-style message ID', { body: '{"ok":true,"result":{"message_id":"local-1"}}' }, 'invalid_response'],
  ['invalid JSON with private data', { body: `not JSON: ${token}` }, 'invalid_response'],
  ['oversized decoded response', { body: `{"ok":true,"result":{"message_id":"looks-valid"}}${' '.repeat(16 * 1024)}` }, 'invalid_response'],
  ['HTTP 401 with private details', { status: 401, body: `raw ${token}` }, 'credentials_rejected'],
  ['Zalo 401 on HTTP 200', { body: '{"ok":false,"error_code":401}' }, 'credentials_rejected'],
  ['Zalo bad request on HTTP 401', { status: 401, body: '{"ok":false,"error_code":400}' }, 'provider_rejected'],
  ['Zalo 403 on HTTP 403', {
    status: 403,
    body: JSON.stringify({ ok: false, error_code: 403, description: `raw ${token}` }),
  }, 'transport_failed'],
  ['bare HTTP 403', { status: 403, body: 'Forbidden' }, 'transport_failed'],
  ['Zalo maintenance on HTTP 200', { body: '{"ok":false,"error_code":503}' }, 'transport_failed'],
  ['Zalo invalid chat', { status: 400, body: '{"ok":false,"error_code":410}' }, 'chat_unavailable'],
  ['Zalo send permission denial', { body: '{"ok":false,"error_code":422}' }, 'sending_not_permitted'],
  ['Zalo content rejection', { body: '{"ok":false,"error_code":423}' }, 'content_rejected'],
  ['Zalo monthly quota exhaustion', { status: 429, body: '{"ok":false,"error_code":429}' }, 'quota_exhausted'],
  ['HTTP 429 without an API code', { status: 429 }, 'provider_rejected'],
  ['redirect to a different origin', { status: 302 }, 'transport_failed'],
  ['network error with request URL', { mode: 'network-error' }, 'transport_failed'],
  ['deadline while reading the response body', { mode: 'stalled-body' }, 'transport_failed'],
] as const satisfies readonly (readonly [string, Fixture, string])[]) {
  void test(`send fails closed on ${name} without retry or error disclosure`, () => {
    expectCli(JSON.stringify(send), { ok: false, code }, [expectedPost('sendMessage', {
      chat_id: send.chat_id,
      text: send.text,
    })], fixture);
  });
}

void test('getMe refuses an explicitly non-bot account', () => {
  expectCli(JSON.stringify(identify), { ok: false, code: 'invalid_response' }, [expectedPost('getMe', {})], {
    body: '{"ok":true,"result":{"id":"account-1","is_bot":false}}',
  });
});
