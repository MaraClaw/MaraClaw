import dns from 'node:dns/promises';
import https from 'node:https';
import type { RequestOptions } from 'node:https';
import { ClientRequest, IncomingMessage } from 'node:http';
import { Socket } from 'node:net';
import type { TestContext } from 'node:test';

/** The mocked provider response, so a test can see whether its body was read to the end or closed early. */
export type Served = { response: IncomingMessage | undefined; pulled: number };

/**
 * Mocks DNS and `https.get` for one provider download. `eager` pushes `pieces` at once and ends the body, `unfinished` never
 * ends it, `paced` hands over one piece per read (counted in `pulled`) so the consumer sets the pace.
 */
export function serve(context: TestContext, pieces: readonly Buffer[], mode: 'eager' | 'unfinished' | 'paced' = 'eager'): Served {
  const served: Served = { response: undefined, pulled: 0 };
  context.mock.method(dns, 'lookup', async () => [{ address: '8.8.8.8', family: 4 }]);
  context.mock.method(https, 'get', (_url: URL, _options: RequestOptions, callback: (response: IncomingMessage) => void) => {
    const request = new ClientRequest({ createConnection: () => new Socket() });
    queueMicrotask(() => {
      const response = new IncomingMessage(new Socket());
      response.statusCode = 200;
      response.headers = {};
      served.response = response;
      if (mode === 'paced') response._read = () => { response.push(pieces[served.pulled++] ?? null); };
      callback(response);
      if (mode !== 'paced') {
        for (const piece of pieces) response.push(piece);
        if (mode === 'eager') response.push(null);
      }
      request.destroy();
    });
    return request;
  });
  return served;
}

/** Sizes requested from `Buffer.alloc`, `allocUnsafe` and `allocUnsafeSlow` for the rest of the test. */
export function recordAllocations(context: TestContext): number[] {
  const sizes: number[] = [];
  const zeroed = Buffer.alloc.bind(Buffer);
  const unsafe = Buffer.allocUnsafe.bind(Buffer);
  const slow = Buffer.allocUnsafeSlow.bind(Buffer);
  context.mock.method(Buffer, 'alloc', (size: number, fill?: string | Uint8Array | number) => { sizes.push(size); return zeroed(size, fill); });
  context.mock.method(Buffer, 'allocUnsafe', (size: number) => { sizes.push(size); return unsafe(size); });
  context.mock.method(Buffer, 'allocUnsafeSlow', (size: number) => { sizes.push(size); return slow(size); });
  return sizes;
}

export async function collect(frames: AsyncIterable<Buffer>): Promise<Buffer> {
  const parts: Buffer[] = [];
  for await (const part of frames) parts.push(part);
  return Buffer.concat(parts);
}
