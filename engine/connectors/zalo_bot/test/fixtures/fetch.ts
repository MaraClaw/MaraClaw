import fs = require('node:fs');

// The child has no network fallback. Record only fixture traffic on its test-only FD 3.
globalThis.fetch = async (input, init) => {
  const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url;
  fs.writeSync(3, `${JSON.stringify({
    url,
    method: init?.method,
    redirect: init?.redirect,
    contentType: new Headers(init?.headers).get('content-type'),
    body: init?.body,
  })}\n`);

  const { FIXTURE_MODE, FIXTURE_STATUS, FIXTURE_BODY } = process.env;
  if (FIXTURE_MODE === 'network-error') throw new TypeError(`fixture error ${url}`);
  if (FIXTURE_MODE === 'stalled-body') {
    const signal = init?.signal;
    return new Response(new ReadableStream<Uint8Array>({
      start(controller) {
        signal?.addEventListener('abort', () => controller.error(signal.reason), { once: true });
      },
    }));
  }
  return new Response(FIXTURE_BODY, {
    status: Number(FIXTURE_STATUS),
    headers: { Location: 'https://must-not-follow.invalid/' },
  });
};
