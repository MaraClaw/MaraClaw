import assert from 'node:assert/strict';
import { test } from 'node:test';
import { getMessageSecretKeyId, MessageSecretStore } from 'baileys';
import type { SignalDataTypeMap } from 'baileys';
import { ParentAuth } from '../src/auth.js';
import { AUTH_LIST_ID_MAX_BYTES, AUTH_LIST_PAGE_LIMIT, BridgeFault, Frames, MAX_FRAME_BYTES } from '../src/protocol.js';
import { byteOrder, faultOf, ParentStore, settle, token } from './support.js';
import type { Frame } from './support.js';

const poisoned = (error: unknown): boolean => error instanceof BridgeFault && error.code === 'auth_store_failed';
const listRequests = (store: ParentStore): Frame[] => store.businessFrames.filter(frame => frame.type === 'auth_list_ids');
const unavailable = (store: ParentStore) => (error: unknown): boolean => {
  const fault = faultOf(error);
  return fault.code === 'auth_read_unavailable' && fault.request?.operation === 'auth_list_ids'
    && fault.request.request_id === listRequests(store).at(-1)?.id;
};
const seed = (store: ParentStore, category: string, ids: readonly string[]): void => {
  store.values.set(category, Object.fromEntries(ids.map(id => [id, '1@lid'])));
};

function listing(auth: ParentAuth, category: keyof SignalDataTypeMap): AsyncIterable<string> {
  const keys = auth.state.keys;
  if (!keys.listIds) assert.fail('the parent-backed key store implements listIds');
  return keys.listIds(category);
}
async function collect(auth: ParentAuth, category: keyof SignalDataTypeMap): Promise<string[]> {
  const ids: string[] = [];
  for await (const id of listing(auth, category)) ids.push(id);
  return ids;
}
function respond(store: ParentStore, frame: Frame | undefined, value: unknown): void {
  assert.ok(frame);
  store.reply({ type: 'result', id: frame.id, token, ok: true, value: JSON.parse(JSON.stringify(value)), error: null });
}

test('lists a category through keyset pages in UTF-8 byte order', async () => {
  const store = new ParentStore();
  const ids = Array.from({ length: 150 }, (_, index) => `chat_${String(index).padStart(4, '0')}`);
  seed(store, 'lid-mapping', ids.toReversed());
  const auth = new ParentAuth(store.peer, null, () => assert.fail('store failed'));
  try {
    assert.deepEqual(await collect(auth, 'lid-mapping'), ids);
    assert.deepEqual(listRequests(store).map(frame => [frame['category'], frame['after'], frame['limit']]), [
      ['lid-mapping', null, AUTH_LIST_PAGE_LIMIT],
      ['lid-mapping', ids[AUTH_LIST_PAGE_LIMIT - 1], AUTH_LIST_PAGE_LIMIT],
      ['lid-mapping', ids[2 * AUTH_LIST_PAGE_LIMIT - 1], AUTH_LIST_PAGE_LIMIT],
    ]);
  } finally { auth.close(); store.peer.close(); }
});
test('a category that fills whole pages ends on the empty page after them', async () => {
  const store = new ParentStore();
  const ids = Array.from({ length: 2 * AUTH_LIST_PAGE_LIMIT }, (_, index) => `id${String(index).padStart(3, '0')}`);
  seed(store, 'session', ids);
  const auth = new ParentAuth(store.peer, null, () => assert.fail('store failed'));
  try {
    assert.deepEqual(await collect(auth, 'session'), ids);
    assert.equal(listRequests(store).length, 3);
  } finally { auth.close(); store.peer.close(); }
});
test('orders ids as the parent does, by UTF-8 bytes, not by locale or UTF-16 units', async () => {
  const store = new ParentStore();
  seed(store, 'session', ['a_1', 'B_1', '_x', 'a1', 'Z', '\u{1F600}', '\uFF5E']);
  const auth = new ParentAuth(store.peer, null, () => assert.fail('store failed'));
  try {
    assert.deepEqual(await collect(auth, 'session'), ['B_1', 'Z', '_x', 'a1', 'a_1', '\uFF5E', '\u{1F600}']);
  } finally { auth.close(); store.peer.close(); }
});
test('an empty category yields nothing after one request', async () => {
  const store = new ParentStore();
  const auth = new ParentAuth(store.peer, null, () => assert.fail('store failed'));
  try {
    assert.deepEqual(await collect(auth, 'message-secret'), []);
    assert.equal(listRequests(store).length, 1);
  } finally { auth.close(); store.peer.close(); }
});
test('lists committed keys only: deletions and other categories are excluded and values are never decoded', async () => {
  const store = new ParentStore();
  const auth = new ParentAuth(store.peer, null, () => assert.fail('store failed'));
  try {
    await auth.state.keys.set({ 'lid-mapping': { a: '1@lid', b: '2@lid', c: '3@lid' }, 'device-list': { x: ['1'] } });
    await auth.state.keys.set({ 'lid-mapping': { b: null } });
    store.values.set('session', { undecodable: 'not-a-session' });
    assert.deepEqual(await collect(auth, 'lid-mapping'), ['a', 'c']);
    assert.deepEqual(await collect(auth, 'session'), ['undecodable']);
  } finally { auth.close(); store.peer.close(); }
});
test('waits for queued mutations before reading a page', async () => {
  const store = new ParentStore();
  store.automatic = false;
  const auth = new ParentAuth(store.peer, null, () => assert.fail('store failed'));
  try {
    const write = auth.state.keys.set({ 'lid-mapping': { a: '1@lid' } });
    const listed = collect(auth, 'lid-mapping');
    await settle();
    assert.deepEqual(store.businessFrames.map(frame => frame.type), ['auth_set']);
    store.automatic = true;
    const mutation = store.businessFrames[0]; assert.ok(mutation);
    store.ack(mutation);
    await write;
    assert.deepEqual(await listed, ['a']);
  } finally { auth.close(); store.peer.close(); }
});
test('accepts a page of maximum-length ids and keeps its frame far below the frame cap', async () => {
  const worst = Array.from({ length: AUTH_LIST_PAGE_LIMIT }, (_, index) =>
    String(index).padStart(3, '0').padEnd(AUTH_LIST_ID_MAX_BYTES, '\u0001'));
  const line = `${JSON.stringify({ type: 'result', id: 'i'.repeat(256), token: 't'.repeat(512), ok: true, value: worst, error: null })}\n`;
  assert.ok(Buffer.byteLength(line) * 4 <= MAX_FRAME_BYTES, `${Buffer.byteLength(line)} bytes`);
  assert.equal(new Frames().push(Buffer.from(line)).length, 1);
  const store = new ParentStore();
  store.automatic = false;
  const auth = new ParentAuth(store.peer, null, () => assert.fail('store failed'));
  try {
    const listed = collect(auth, 'session');
    await settle();
    respond(store, listRequests(store)[0], worst);
    await settle();
    respond(store, listRequests(store)[1], []);
    assert.deepEqual(await listed, worst);
  } finally { auth.close(); store.peer.close(); }
});

const full = Array.from({ length: AUTH_LIST_PAGE_LIMIT }, (_, index) => `k${String(index).padStart(3, '0')}`);
const malformed: readonly (readonly [string, readonly unknown[]])[] = [
  ['a non-array value', [{ a: 1 }]],
  ['non-string entries', [[1, 2]]],
  ['a page longer than the limit', [[...full, 'k999']]],
  ['ids that do not increase', [['b', 'a']]],
  ['a repeated id', [['a', 'a']]],
  ['an id over the byte cap', [['x'.repeat(AUTH_LIST_ID_MAX_BYTES + 1)]]],
  ['a multibyte id over the byte cap', [['\u00e9'.repeat(AUTH_LIST_ID_MAX_BYTES / 2 + 1)]]],
  ['a second page that restarts at the cursor', [full, [full[AUTH_LIST_PAGE_LIMIT - 1]]]],
  ['a second page that goes backwards', [full, ['a000']]],
];
for (const [name, pages] of malformed) {
  test(`poisons the store on ${name}`, async () => {
    const store = new ParentStore();
    store.automatic = false;
    let failures = 0;
    const auth = new ParentAuth(store.peer, null, () => { failures++; });
    try {
      const iterator = listing(auth, 'session')[Symbol.asyncIterator]();
      let pending = iterator.next();
      let answered = 0;
      for (const page of pages) {
        await settle();
        respond(store, listRequests(store)[answered++], page);
        for (let index = 0; index < (Array.isArray(page) ? page.length : 0) && answered < pages.length; index++) {
          assert.equal((await pending).done, false);
          pending = iterator.next();
        }
      }
      await assert.rejects(pending, poisoned);
      assert.equal(failures, 1);
      await assert.rejects(auth.barrier());
      assert.equal(listRequests(store).length, answered);
    } finally { auth.close(); store.peer.close(); }
  });
}
test('a parent rejection poisons the store', async () => {
  const store = new ParentStore();
  store.accept = false;
  let failures = 0;
  const auth = new ParentAuth(store.peer, null, () => { failures++; });
  try {
    await assert.rejects(collect(auth, 'session'), poisoned);
    assert.equal(failures, 1);
    await assert.rejects(auth.barrier());
  } finally { auth.close(); store.peer.close(); }
});
test('a page that never answers times out after 15 seconds as a read outage and poisons the store', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const store = new ParentStore();
  store.automatic = false;
  let failures = 0;
  const auth = new ParentAuth(store.peer, null, () => { failures++; });
  try {
    const listed = assert.rejects(collect(auth, 'session'), unavailable(store));
    await settle();
    t.mock.timers.tick(15000);
    await listed;
    assert.equal(failures, 1);
  } finally { auth.close(); store.peer.close(); }
});
test('a closed or poisoned store lists nothing and sends no request', async () => {
  const store = new ParentStore();
  store.accept = false;
  const auth = new ParentAuth(store.peer, null, () => undefined);
  try {
    await assert.rejects(auth.save());
    const before = store.businessFrames.length;
    await assert.rejects(collect(auth, 'session'), poisoned);
    assert.equal(store.businessFrames.length, before);
  } finally { auth.close(); store.peer.close(); }
  const idle = new ParentStore();
  const closed = new ParentAuth(idle.peer, null, () => assert.fail('store failed'));
  closed.close();
  await assert.rejects(collect(closed, 'session'), poisoned);
  assert.equal(idle.businessFrames.length, 0);
  idle.peer.close();
});

const meId = '10000000001@s.whatsapp.net';
const chat = '10000000002@s.whatsapp.net';
const stranger = '10000000003@s.whatsapp.net';
const group = '120363000000000001@g.us';
type Seed = { readonly key: { readonly remoteJid: string; readonly fromMe: boolean; readonly id: string; readonly participant?: string };
  readonly timestampS: number | undefined; readonly secret: Buffer };
let secrets = 0;
const record = (key: Seed['key'], timestampS: number | undefined): Seed => ({ key, timestampS, secret: Buffer.alloc(32, ++secrets) });
const numbered = (prefix: string, count: number): string[] => Array.from({ length: count }, (_, index) => `${prefix}${String(index).padStart(4, '0')}`);
const idOf = (entry: Seed): string => getMessageSecretKeyId(entry.key, meId) ?? assert.fail('message secret id');

test('forgetChat reaches message secrets persisted before a restart, and only the cleared chat', async () => {
  const cleared = numbered('A', 70).map((id, index) => record({ remoteJid: chat, fromMe: false, id }, 1000 + index));
  const untimed = record({ remoteJid: chat, fromMe: false, id: 'ANOTIME' }, undefined);
  const sent = record({ remoteJid: chat, fromMe: true, id: 'ASENT1' }, 1010);
  const other = numbered('B', 5).map((id, index) => record({ remoteJid: stranger, fromMe: false, id }, 1000 + index));
  const inGroup = numbered('G', 3).map((id, index) => record({ remoteJid: group, fromMe: false, participant: chat, id }, 1000 + index));
  const everything = [...cleared, untimed, sent, ...other, ...inGroup];
  const store = new ParentStore();
  const stored = (): string[] => Object.keys(store.values.get('message-secret') ?? {}).sort(byteOrder);
  const expected = (entries: readonly Seed[]): string[] => entries.map(idOf).sort(byteOrder);
  const forget = async (jid: string, untilS?: number): Promise<void> => {
    const auth = new ParentAuth(store.peer, null, () => assert.fail('store failed'));
    const fresh = new MessageSecretStore(auth.state.keys, () => meId);
    try { await fresh.forgetChat(jid, untilS); } finally { fresh.close(); auth.close(); }
  };
  try {
    const firstRun = new ParentAuth(store.peer, null, () => assert.fail('store failed'));
    const writer = new MessageSecretStore(firstRun.state.keys, () => meId);
    for (const entry of everything) {
      writer.remember(entry.key, { conversation: 'synthetic', messageContextInfo: { messageSecret: entry.secret } }, entry.timestampS);
    }
    await writer.flush(); writer.close(); firstRun.close();
    assert.deepEqual(stored(), expected(everything));

    const secondRun = new ParentAuth(store.peer, null, () => assert.fail('store failed'));
    const reader = new MessageSecretStore(secondRun.state.keys, () => meId);
    const early = cleared[3] ?? assert.fail('seed');
    const grouped = inGroup[1] ?? assert.fail('seed');
    assert.deepEqual(await reader.get(early.key), { messageSecret: early.secret, timestampS: early.timestampS });
    assert.deepEqual(await reader.get(grouped.key), { messageSecret: grouped.secret, timestampS: grouped.timestampS });
    reader.close(); secondRun.close();

    await forget(chat, 1034);
    assert.deepEqual(stored(), expected([...cleared.slice(35), ...other, ...inGroup]));
    assert.ok(listRequests(store).length >= 2, 'the scan spanned several pages');

    await forget(chat);
    assert.deepEqual(stored(), expected([...other, ...inGroup]));
    await forget(group);
    assert.deepEqual(stored(), expected(other));
  } finally { store.peer.close(); }
});

for (const answered of [0, 1] as const) {
  test(`a page the parent reports unavailable is a read outage ${answered === 0 ? 'on the first page' : 'after a full page'}`, async () => {
    const store = new ParentStore();
    store.automatic = false;
    const reported: unknown[] = [];
    const auth = new ParentAuth(store.peer, null, fault => { reported.push(fault); });
    try {
      const iterator = listing(auth, 'session')[Symbol.asyncIterator]();
      let pending = iterator.next();
      await settle();
      if (answered === 1) {
        respond(store, listRequests(store)[0], full);
        for (let index = 0; index < full.length; index++) {
          assert.equal((await pending).done, false);
          pending = iterator.next();
        }
        await settle();
      }
      const frame = listRequests(store)[answered];
      assert.ok(frame);
      assert.equal(frame['after'], answered === 0 ? null : full[AUTH_LIST_PAGE_LIMIT - 1]);
      store.reply({ type: 'result', id: frame.id, token, ok: false, value: null, error: 'auth_read_unavailable' });
      await assert.rejects(pending, unavailable(store));
      assert.deepEqual(reported.map(fault => faultOf(fault).code), ['auth_read_unavailable']);
      await assert.rejects(auth.barrier());
      assert.equal(listRequests(store).length, answered + 1);
    } finally { auth.close(); store.peer.close(); }
  });
}
test('a parent rejection of a page names its request and stays a store failure', async () => {
  const store = new ParentStore();
  store.accept = false;
  const auth = new ParentAuth(store.peer, null, () => undefined);
  try {
    await assert.rejects(collect(auth, 'session'), error => {
      const fault = faultOf(error);
      assert.equal(fault.code, 'auth_store_failed');
      assert.deepEqual(fault.request, { operation: 'auth_list_ids', request_id: listRequests(store)[0]?.id });
      return true;
    });
  } finally { auth.close(); store.peer.close(); }
});