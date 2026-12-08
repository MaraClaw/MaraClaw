import sdk = require('zalo-bot-js');
import process = require('node:process');

const { stdin, stdout } = process;
const origin = 'https://bot-api.zaloplatforms.com';
const requestLimit = 32 * 1024;
const responseLimit = 16 * 1024;
const deadlineMs = 5_000;
const tokenPattern = /^[A-Za-z0-9._:-]{1,256}$/;
const accountIdPattern = /^[A-Za-z0-9._-]{1,64}$/;
const oneAttempt = { retryPolicy: { maxAttempts: 1 } };

type RequestFrame =
  | { readonly action: 'identify'; readonly token: string }
  | { readonly action: 'send'; readonly token: string; readonly chat_id: string; readonly text: string };
type ProviderFailure = 'credentials_rejected' | 'provider_rejected' | 'transport_failed' | 'invalid_response';
type Reply = { readonly ok: true; readonly id: string }
  | { readonly ok: false; readonly code: ProviderFailure | 'invalid_request' };

// BaseRequest keeps ZaloError instances intact when normalizing transport failures.
class BridgeFailure extends sdk.ZaloError {
  constructor(readonly code: ProviderFailure) { super(code); }
}

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function decodeJson(bytes: Uint8Array): unknown {
  return JSON.parse(new TextDecoder('utf-8', { fatal: true, ignoreBOM: true }).decode(bytes));
}

async function readRequest(): Promise<RequestFrame | undefined> {
  const chunks: Buffer[] = [];
  let size = 0;
  try {
    for await (const chunk of stdin) {
      if (!Buffer.isBuffer(chunk)) return undefined;
      size += chunk.length;
      if (size > requestLimit) return undefined;
      chunks.push(chunk);
    }
    const value = decodeJson(Buffer.concat(chunks, size));
    if (!isObject(value)) return undefined;
    const { action, token, chat_id, text } = value;
    if (typeof token !== 'string' || !tokenPattern.test(token)) return undefined;
    const fields = Object.keys(value).length;
    if (action === 'identify' && fields === 2) return { action, token };
    if (action === 'send' && fields === 4 && typeof chat_id === 'string' && accountIdPattern.test(chat_id)
      && typeof text === 'string' && text.isWellFormed() && text.trim() !== '' && [...text].length <= 2_000) {
      return { action, token, chat_id, text };
    }
    return undefined;
  } catch (error) {
    if (error instanceof Error) return undefined;
    throw error;
  }
}

async function readResponse(response: Response): Promise<unknown> {
  if (!response.body) throw new BridgeFailure('invalid_response');
  const reader = response.body.getReader();
  const bytes = Buffer.alloc(responseLimit);
  let size = 0;
  try {
    for (;;) {
      const chunk = await reader.read();
      if (chunk.done) break;
      if (size + chunk.value.byteLength > bytes.length) throw new BridgeFailure('invalid_response');
      bytes.set(chunk.value, size);
      size += chunk.value.byteLength;
    }
  } finally {
    reader.releaseLock();
  }
  try {
    return decodeJson(bytes.subarray(0, size));
  } catch (error) {
    if (error instanceof SyntaxError || error instanceof TypeError) throw new BridgeFailure('invalid_response');
    throw error;
  }
}

class OfficialRequest extends sdk.BaseRequest {
  override readonly readTimeout = deadlineMs;

  constructor(private readonly frame: RequestFrame) { super(); }

  override async initialize(): Promise<void> { /* No resources before the one request. */ }
  override async shutdown(): Promise<void> { /* Each request owns its deadline and body. */ }

  protected override async doRequest(url: string, method: 'GET' | 'POST', data?: Record<string, unknown>) {
    const endpoint = this.frame.action === 'identify' ? 'getMe' : 'sendMessage';
    if (method !== 'POST' || url !== `${origin}/bot${this.frame.token}/${endpoint}`) {
      throw new BridgeFailure('transport_failed');
    }

    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), this.readTimeout);
    try {
      const response = await fetch(url, {
        method,
        redirect: 'error',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(data ?? {}),
        signal: controller.signal,
      });
      const { status } = response;
      if (status === 401 || status === 403) throw new BridgeFailure('credentials_rejected');
      if (status < 200 || (status >= 300 && status < 400) || status >= 500) {
        throw new BridgeFailure('transport_failed');
      }
      if (!response.ok) throw new BridgeFailure('provider_rejected');
      const payload = await readResponse(response);
      if (!isObject(payload)) throw new BridgeFailure('invalid_response');
      if (payload['ok'] === false) throw new BridgeFailure('provider_rejected');
      const result = payload['result'];
      if (payload['ok'] !== true || !isObject(result)) throw new BridgeFailure('invalid_response');

      // Only a validated receipt reaches SDK model construction, never its synthetic ID path.
      if (endpoint === 'getMe') {
        const id = result['id'];
        if (typeof id !== 'string' || !accountIdPattern.test(id) || result['is_bot'] === false) {
          throw new BridgeFailure('invalid_response');
        }
        return { status, body: JSON.stringify({ ok: true, result: { id } }) };
      }

      const id = result['message_id'];
      if (typeof id !== 'string' || id.trim() === '' || !id.isWellFormed() || id.startsWith('local-')) {
        throw new BridgeFailure('invalid_response');
      }
      return { status, body: JSON.stringify({ ok: true, result: { message_id: id } }) };
    } finally {
      clearTimeout(timeout);
      controller.abort();
    }
  }
}

async function reply(): Promise<Reply> {
  try {
    const frame = await readRequest();
    if (!frame) return { ok: false, code: 'invalid_request' };
    const request = new OfficialRequest(frame);
    const bot = new sdk.Bot({ token: frame.token, baseUrl: origin, request, pollingRequest: request });
    switch (frame.action) {
      case 'identify':
        return { ok: true, id: (await bot.getMe(oneAttempt)).id };
      case 'send':
        return { ok: true, id: (await bot.sendMessage(frame.chat_id, frame.text, { requestOptions: oneAttempt })).messageId };
      default:
        frame satisfies never;
        return { ok: false, code: 'invalid_request' };
    }
  } catch (error) {
    return { ok: false, code: error instanceof BridgeFailure ? error.code : 'transport_failed' };
  }
}

void reply().then((result) => stdout.write(`${JSON.stringify(result)}\n`));
