import assert from 'node:assert/strict';
import { test } from 'node:test';
import { addTransactionCapability, Curve, generateSignalPubKey, getMessageSecretKeyId, initAuthCreds, MessageSecretStore, proto } from 'baileys';
import { makeLibSignalRepository } from 'baileys/lib/Signal/libsignal.js';
import pino from 'pino';
import { z } from 'zod';
import { ParentAuth } from '../src/auth.js';
import { decodeCreds, encode, parseKey } from '../src/auth-codec.js';
import { faultOf, ParentStore, settle } from './support.js';

function signalRepository(auth: ParentAuth) {
  const logger = pino({ level: 'silent' });
  const keys = addTransactionCapability(auth.state.keys, logger, { maxCommitRetries: 1, delayBetweenTriesMs: 0 });
  return makeLibSignalRepository({ creds: auth.state.creds, keys }, logger);
}

test('round-trips binary keys and applies null deletions through committed parent RPC', async () => {
  const store = new ParentStore();
  const auth = new ParentAuth(store.peer, null, () => assert.fail('store failed'));
  const key = Buffer.from([0, 255, 17, 42]);
  try {
    await auth.state.keys.set({ 'identity-key': { a: key }, 'pre-key': { b: { public: key, private: key } } });
    assert.deepEqual(await auth.state.keys.get('identity-key', ['a', 'missing']), { a: key });
    assert.deepEqual(await auth.state.keys.get('pre-key', ['b']), { b: { public: key, private: key } });
    await auth.state.keys.set({ 'identity-key': { a: null } });
    assert.deepEqual(await auth.state.keys.get('identity-key', ['a']), {});
  } finally { auth.close(); store.peer.close(); }
});
test('persists arbitrary Signal categories without a category whitelist', async () => {
  const store = new ParentStore();
  const auth = new ParentAuth(store.peer, null, () => assert.fail('store failed'));
  try {
    const update = Object.assign({ session: {} }, { 'future-signal-category': { first: Buffer.from([4, 9]), deleted: null } });
    await auth.state.keys.set(update);
    assert.deepEqual(store.values.get('future-signal-category'), { first: { type: 'Buffer', data: 'BAk=' } });
  } finally { auth.close(); store.peer.close(); }
});
test('commits a whole multi-category SignalDataSet through one auth_set RPC', async () => {
  const store = new ParentStore();
  const auth = new ParentAuth(store.peer, null, () => assert.fail('store failed'));
  try {
    const update = Object.assign({ 'identity-key': { a: Buffer.from([1]) }, 'pre-key': { b: null } },
      { 'future-signal-category': { c: '123@lid' } });
    await auth.state.keys.set(update);
    assert.deepEqual(store.businessFrames.map(entry => entry.type), ['auth_set']);
    assert.deepEqual(store.businessFrames[0]?.['batches'], [
      { category: 'identity-key', values: { a: { type: 'Buffer', data: 'AQ==' } } },
      { category: 'pre-key', values: { b: null } },
      { category: 'future-signal-category', values: { c: '123@lid' } },
    ]);
  } finally { auth.close(); store.peer.close(); }
});
test('a failed whole-set commit poisons the store and starts no dependent I/O', async () => {
  const store = new ParentStore();
  store.accept = false;
  let failures = 0;
  const auth = new ParentAuth(store.peer, null, () => { failures++; });
  try {
    await assert.rejects(Promise.resolve().then(() => auth.state.keys.set({ session: { a: null }, 'lid-mapping': { b: '1@lid' } })));
    await assert.rejects(Promise.resolve().then(() => auth.state.keys.get('session', ['a'])));
    assert.equal(failures, 1);
    assert.deepEqual(store.businessFrames.map(entry => entry.type), ['auth_set']);
    assert.equal(store.values.size, 0);
  } finally { auth.close(); store.peer.close(); }
});
test('saves full merged credentials and restores BufferJSON binary material', async () => {
  const store = new ParentStore();
  const auth = new ParentAuth(store.peer, null, () => assert.fail('store failed'));
  try {
    const initial = encode(auth.state.creds);
    await auth.save({ registered: true });
    await auth.save({ platform: 'controlled-platform' });
    const last = store.businessFrames.at(-1);
    assert.ok(last);
    const restored = decodeCreds(z.string().parse(last['creds']));
    assert.equal(restored.registered, true);
    assert.equal(restored.platform, 'controlled-platform');
    assert.deepEqual(restored.noiseKey, decodeCreds(initial).noiseKey);
    assert.ok(Buffer.isBuffer(restored.noiseKey.private));
  } finally { auth.close(); store.peer.close(); }
});
test('serializes mutation RPCs and holds dependent reads until committed ACK', async () => {
  const store = new ParentStore();
  store.automatic = false;
  const auth = new ParentAuth(store.peer, null, () => assert.fail('store failed'));
  try {
    const first = auth.save({ registered: true });
    const second = auth.save({ platform: 'next' });
    const read = auth.state.keys.get('lid-mapping', ['self']);
    await settle();
    assert.equal(store.businessFrames.length, 1);
    const frame = store.businessFrames[0]; assert.ok(frame);
    store.automatic = true;
    store.ack(frame);
    await Promise.all([first, second, read]);
    assert.deepEqual(store.businessFrames.map(entry => entry.type), ['creds_set', 'creds_set', 'auth_get']);
  } finally { auth.close(); store.peer.close(); }
});
test('poisons the auth barrier and stops dependent work when a commit fails', async () => {
  const store = new ParentStore();
  store.accept = false;
  let failures = 0;
  const auth = new ParentAuth(store.peer, null, () => { failures++; });
  try {
    await assert.rejects(Promise.resolve().then(() => auth.state.keys.set({ 'lid-mapping': { a: '123@lid' } })));
    await assert.rejects(auth.barrier());
    await assert.rejects(Promise.resolve().then(() => auth.state.keys.get('session', ['a'])));
    assert.equal(failures, 1);
    assert.equal(store.businessFrames.length, 1);
  } finally { auth.close(); store.peer.close(); }
});
test('fails closed when parent key material has an invalid shape', async () => {
  const store = new ParentStore();
  store.values.set('session', { invalid: 'not-binary' });
  let failures = 0;
  const auth = new ParentAuth(store.peer, null, () => { failures++; });
  try {
    await assert.rejects(Promise.resolve().then(() => auth.state.keys.get('session', ['invalid'])));
    assert.equal(failures, 1);
    await assert.rejects(auth.barrier());
  } finally { auth.close(); store.peer.close(); }
});

test('restores SDK protobuf account bytes after a committed paired-credentials save', async () => {
  const store = new ParentStore();
  const auth = new ParentAuth(store.peer, null, () => assert.fail('store failed'));
  const details = Buffer.from([1, 2, 3, 4]);
  const account = proto.ADVSignedDeviceIdentity.fromObject({ details,
    accountSignatureKey: Buffer.alloc(32, 2), accountSignature: Buffer.alloc(64, 3),
    deviceSignature: Buffer.alloc(64, 4) });
  try {
    await auth.save({ account });
    const frame = store.businessFrames.at(-1); assert.ok(frame);
    const restored = decodeCreds(z.string().parse(frame['creds']));
    assert.deepEqual(restored.account?.details, details);
    assert.deepEqual(restored.account?.accountSignatureKey, account.accountSignatureKey);
    assert.deepEqual(restored.noiseKey, auth.state.creds.noiseKey);
  } finally { auth.close(); store.peer.close(); }
});

test('reads SDK protobuf app-state key bytes after an acknowledged parent-store write', async () => {
  const store = new ParentStore();
  const auth = new ParentAuth(store.peer, null, () => assert.fail('store failed'));
  const keyData = Buffer.alloc(32, 5);
  const key = proto.Message.AppStateSyncKeyData.fromObject({ keyData,
    fingerprint: { rawId: 1, currentIndex: 0, deviceIndexes: [1, 2] }, timestamp: '123' });
  try {
    await auth.state.keys.set({ 'app-state-sync-key': { paired: key } });
    const restored = await auth.state.keys.get('app-state-sync-key', ['paired']);
    assert.deepEqual(restored['paired']?.keyData, keyData);
    assert.deepEqual(restored['paired']?.fingerprint?.deviceIndexes, [1, 2]);
    assert.equal(restored['paired']?.timestamp?.toString(), '123');
  } finally { auth.close(); store.peer.close(); }
});

test('keeps SDK message secrets with their send and expiry times through the parent store', async () => {
  const store = new ParentStore();
  const auth = new ParentAuth(store.peer, null, () => assert.fail('store failed'));
  const meId = '10000000001@s.whatsapp.net';
  const key = { remoteJid: '10000000002@s.whatsapp.net', fromMe: false, id: 'SYNTHETICSECRET1' };
  const messageSecret = Buffer.alloc(32, 7);
  const timestampS = Math.floor(Date.now() / 1000);
  const writer = new MessageSecretStore(auth.state.keys, () => meId);
  const reader = new MessageSecretStore(auth.state.keys, () => meId);
  try {
    writer.remember(key, { conversation: 'synthetic', messageContextInfo: { messageSecret } }, timestampS, 86400);
    await writer.flush();
    const id = getMessageSecretKeyId(key, meId) ?? assert.fail('message secret id');
    assert.deepEqual(await auth.state.keys.get('message-secret', [id]),
      { [id]: { secret: messageSecret, timestampS, expiresAtS: timestampS + 86400 } });
    assert.deepEqual(await reader.get(key), { messageSecret, timestampS });
    assert.throws(() => parseKey('message-secret', { secret: 'not-bytes' }), z.ZodError);
  } finally { writer.close(); reader.close(); auth.close(); store.peer.close(); }
});

test('keeps nullable protobuf fields and unknown credential fields while rejecting malformed byte strings', () => {
  const encoded = encode({ ...initAuthCreds(), providerField: 'retained',
    account: { details: null, accountSignatureKey: '', providerField: 'retained-account' } });
  const restored = decodeCreds(encoded);
  assert.equal(restored.account?.details, null);
  assert.deepEqual(restored.account?.accountSignatureKey, Buffer.alloc(0));
  const extras = z.object({ providerField: z.string(), account: z.object({ providerField: z.string() }) }).parse(restored);
  assert.equal(extras.providerField, 'retained');
  assert.equal(extras.account.providerField, 'retained-account');
  assert.throws(() => decodeCreds(encode({ ...initAuthCreds(), account: { details: '***' } })), z.ZodError);
  assert.throws(() => parseKey('app-state-sync-key', { keyData: '***' }), z.ZodError);
});

test('restores non-empty SDK sessions and exchanges messages after parent-store reload', async () => {
  const senderStore = new ParentStore();
  const receiverStore = new ParentStore();
  let failures = 0;
  const sender = new ParentAuth(senderStore.peer, null, () => { failures++; });
  const receiver = new ParentAuth(receiverStore.peer, null, () => { failures++; });
  const senderRepo = signalRepository(sender);
  const receiverRepo = signalRepository(receiver);
  const preKey = Curve.generateKeyPair();
  const receiverCreds = receiver.state.creds;
  const receiverJid = '10000000002@s.whatsapp.net';
  const senderJid = '10000000001@s.whatsapp.net';
  let restored: ParentAuth | undefined;
  let restoredRepo: ReturnType<typeof signalRepository> | undefined;
  try {
    await receiver.state.keys.set({ 'pre-key': { '1': preKey } });
    await senderRepo.injectE2ESession({ jid: receiverJid, session: {
      registrationId: receiverCreds.registrationId,
      identityKey: generateSignalPubKey(receiverCreds.signedIdentityKey.public),
      signedPreKey: { keyId: receiverCreds.signedPreKey.keyId,
        publicKey: generateSignalPubKey(receiverCreds.signedPreKey.keyPair.public),
        signature: receiverCreds.signedPreKey.signature },
      preKey: { keyId: 1, publicKey: generateSignalPubKey(preKey.public) },
    } });
    const savedCreds = encode(sender.state.creds);
    senderRepo.close?.();
    sender.close();
    restored = new ParentAuth(senderStore.peer, savedCreds, () => { failures++; });
    restoredRepo = signalRepository(restored);
    assert.equal((await restoredRepo.validateSession(receiverJid)).exists, true);
    const plaintext = Buffer.from('synthetic self-chat payload');
    const encrypted = await restoredRepo.encryptMessage({ jid: receiverJid, data: plaintext });
    const decrypted = await receiverRepo.decryptMessage({ jid: senderJid,
      type: encrypted.type, ciphertext: encrypted.ciphertext });
    assert.deepEqual(Buffer.from(decrypted), plaintext);
    const reply = Buffer.from('synthetic encrypted reply');
    const encryptedReply = await receiverRepo.encryptMessage({ jid: senderJid, data: reply });
    const decryptedReply = await restoredRepo.decryptMessage({ jid: receiverJid,
      type: encryptedReply.type, ciphertext: encryptedReply.ciphertext });
    assert.deepEqual(Buffer.from(decryptedReply), reply);
    assert.equal(failures, 0);
  } finally {
    senderRepo.close?.(); receiverRepo.close?.(); restoredRepo?.close?.();
    sender.close(); receiver.close(); restored?.close();
    senderStore.peer.close(); receiverStore.peer.close();
  }
});

test('keeps SDK sender-key serialization as bytes through the parent store', async () => {
  const senderStore = new ParentStore();
  const receiverStore = new ParentStore();
  const sender = new ParentAuth(senderStore.peer, null, () => assert.fail('sender store failed'));
  const receiver = new ParentAuth(receiverStore.peer, null, () => assert.fail('receiver store failed'));
  const senderRepo = signalRepository(sender);
  const receiverRepo = signalRepository(receiver);
  const group = '10000000000@g.us';
  const authorJid = '10000000001@s.whatsapp.net';
  const plaintext = Buffer.from('synthetic sender-key payload');
  try {
    const encrypted = await senderRepo.encryptGroupMessage({ group, meId: authorJid, data: plaintext });
    await receiverRepo.processSenderKeyDistributionMessage({ authorJid, item: {
      groupId: group, axolotlSenderKeyDistributionMessage: encrypted.senderKeyDistributionMessage,
    } });
    const decrypted = await receiverRepo.decryptGroupMessage({ group, authorJid, msg: encrypted.ciphertext });
    assert.deepEqual(Buffer.from(decrypted), plaintext);
    assert.throws(() => parseKey('session', Buffer.from([1, 2])), z.ZodError);
    assert.throws(() => parseKey('session', { version: 'v1', _sessions: { broken: null } }), z.ZodError);
    assert.throws(() => parseKey('session', { version: 'v1', _sessions: { broken: {} } }), z.ZodError);
  } finally {
    senderRepo.close?.(); receiverRepo.close?.(); sender.close(); receiver.close();
    senderStore.peer.close(); receiverStore.peer.close();
  }
});

test('a key lookup the parent reports unavailable is a read outage naming the exact request, never an empty answer', async () => {
  const store = new ParentStore();
  store.readOutage = true;
  const reported: unknown[] = [];
  const auth = new ParentAuth(store.peer, null, fault => { reported.push(fault); });
  try {
    await assert.rejects(Promise.resolve().then(() => auth.state.keys.get('session', ['canary-key-id'])), error => {
      const fault = faultOf(error);
      assert.equal(fault.code, 'auth_read_unavailable');
      assert.deepEqual(fault.request, { operation: 'auth_get', request_id: store.businessFrames[0]?.id });
      return true;
    });
    assert.deepEqual(reported.map(fault => faultOf(fault).code), ['auth_read_unavailable']);
    await assert.rejects(auth.barrier());
    assert.equal(store.businessFrames.length, 1);
  } finally { auth.close(); store.peer.close(); }
});

const writes = [
  ['auth_set', (auth: ParentAuth) => Promise.resolve().then(() => auth.state.keys.set({ 'lid-mapping': { a: '1@lid' } }))],
  ['creds_set', (auth: ParentAuth) => auth.save({ platform: 'next' })],
] as const;
for (const [operation, write] of writes) {
  test(`an outage reported for ${operation} is still a store failure: only an exact read can be unavailable`, async () => {
    const store = new ParentStore();
    store.accept = false;
    store.rejection = 'auth_read_unavailable';
    const auth = new ParentAuth(store.peer, null, () => undefined);
    try {
      await assert.rejects(write(auth), error => {
        const fault = faultOf(error);
        assert.equal(fault.code, 'auth_store_failed');
        assert.deepEqual(fault.request, { operation, request_id: store.businessFrames[0]?.id });
        return true;
      });
    } finally { auth.close(); store.peer.close(); }
  });
}

test('a malformed key the parent answered is a store failure, never a read outage', async () => {
  const store = new ParentStore();
  store.values.set('session', { invalid: 'not-binary' });
  const reported: unknown[] = [];
  const auth = new ParentAuth(store.peer, null, fault => { reported.push(fault); });
  try {
    await assert.rejects(Promise.resolve().then(() => auth.state.keys.get('session', ['invalid'])), error => {
      assert.equal(faultOf(error).code, 'auth_store_failed');
      return true;
    });
    assert.deepEqual(reported.map(fault => faultOf(fault).code), ['auth_store_failed']);
  } finally { auth.close(); store.peer.close(); }
});

test('a key lookup nobody answers is a read outage after 15 seconds, naming the request', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const store = new ParentStore();
  store.automatic = false;
  const auth = new ParentAuth(store.peer, null, () => undefined);
  try {
    const read = assert.rejects(Promise.resolve().then(() => auth.state.keys.get('session', ['a'])), error => {
      const fault = faultOf(error);
      assert.equal(fault.code, 'auth_read_unavailable');
      assert.deepEqual(fault.request, { operation: 'auth_get', request_id: store.businessFrames[0]?.id });
      return true;
    });
    await settle();
    t.mock.timers.tick(15000);
    await read;
  } finally { auth.close(); store.peer.close(); }
});

test('a write nobody answers stays a store failure after 15 seconds: its outcome is unknown', async t => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  const store = new ParentStore();
  store.automatic = false;
  const auth = new ParentAuth(store.peer, null, () => undefined);
  try {
    const write = assert.rejects(auth.save({ platform: 'next' }), error => {
      const fault = faultOf(error);
      assert.equal(fault.code, 'auth_store_failed');
      assert.deepEqual(fault.request, { operation: 'creds_set', request_id: store.businessFrames[0]?.id });
      return true;
    });
    await settle();
    t.mock.timers.tick(15000);
    await write;
  } finally { auth.close(); store.peer.close(); }
});

test('an outage report names the request and never the key ids or values it asked for', async () => {
  const store = new ParentStore();
  store.readOutage = true;
  const auth = new ParentAuth(store.peer, null, () => undefined);
  try {
    await assert.rejects(Promise.resolve().then(() => auth.state.keys.get('session', ['canary-key-id'])), error => {
      assert.doesNotMatch(JSON.stringify(faultOf(error)) + (error instanceof Error ? error.message : ''), /canary-key-id/);
      return true;
    });
    assert.doesNotMatch(JSON.stringify(store.frames.filter(frame => frame.type !== 'auth_get')), /canary-key-id/);
  } finally { auth.close(); store.peer.close(); }
});