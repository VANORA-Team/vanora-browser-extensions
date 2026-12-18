import assert from 'node:assert/strict';
import test from 'node:test';

function listener() {
  const listeners = new Set();
  return {
    addListener(fn) { listeners.add(fn); },
    removeListener(fn) { listeners.delete(fn); },
  };
}

function response(status, body) {
  return {
    ok: status >= 200 && status < 300,
    status,
    async json() { return body; },
  };
}

function deferred() {
  let resolve;
  const promise = new Promise(resolvePromise => { resolve = resolvePromise; });
  return { promise, resolve };
}

async function waitFor(predicate, message) {
  const deadline = Date.now() + 2000;
  while (!predicate()) {
    if (Date.now() > deadline) throw new Error(message);
    await new Promise(resolve => setImmediate(resolve));
  }
}

function makeAPI() {
  const tab = {
    id: 1, windowId: 1, url: 'https://example.test/', title: 'Example',
    status: 'complete', active: true, incognito: false,
  };
  return {
    runtime: {
      getURL: path => `chrome-extension://test/${path}`,
      id: 'test',
      sendMessage: async () => ({ ok: true }),
      onMessage: listener(),
    },
    action: { setBadgeText: async () => {} },
    browserAction: { setBadgeText: async () => {} },
    permissions: { contains: async () => true },
    tabs: {
      onRemoved: listener(),
      onUpdated: listener(),
      get: async () => ({ ...tab }),
      query: async () => [{ ...tab }],
      create: async () => ({ ...tab, id: 2 }),
      update: async () => ({ ...tab }),
      remove: async () => {},
      reload: async () => ({ ...tab }),
      captureTab: async () => 'data:image/png;base64,AAAA',
    },
    scripting: {
      executeScript: async ({ args }) => {
        if (args[1] === 'identity') {
          return [{ frameId: 0, result: { identity: 'document-1', url: tab.url } }];
        }
        return [{ frameId: 0, result: { delivery: 'delivered' } }];
      },
    },
    debugger: {
      attach: async () => {}, detach: async () => {}, sendCommand: async () => ({ data: 'AAAA' }),
    },
  };
}

globalThis.chrome = makeAPI();
Object.defineProperty(globalThis, 'navigator', {
  configurable: true,
  value: { userAgent: 'Mozilla/5.0 Chrome/122.0.0.0 Safari/537.36' },
});
const { connect, disconnect, status } = await import('../src/session.js');

const code = `1234-${'0'.repeat(32)}`;

test('connect reports the popup engine and sends it during pairing', async t => {
  const requests = [];
  const originalFetch = globalThis.fetch;
  globalThis.fetch = async (url, options) => {
    const path = new URL(url).pathname;
    const body = JSON.parse(options.body);
    requests.push({ path, body });
    if (path === '/pair') return response(200, { token: 'a'.repeat(64) });
    if (path === '/poll') return new Promise(() => {});
    if (path === '/disconnect') return response(200, {});
    throw new Error(`Unexpected ${path}`);
  };
  t.after(() => { globalThis.fetch = originalFetch; disconnect(); });
  const result = await connect({ code, tabId: 1, engine: 'edge' });
  assert.equal(result.engine, 'edge');
  assert.equal(result.phase, 'active');
  assert.deepEqual(requests.find(request => request.path === '/pair').body, {
    code, engine: 'edge',
  });
});

test('a late 409 reply does not tear down an otherwise healthy session', async t => {
  const originalFetch = globalThis.fetch;
  const firstReplySeen = deferred();
  const firstReplyResponse = deferred();
  const releaseSecondPoll = deferred();
  let pollCount = 0;
  let disconnectCount = 0;
  let secondReplySeen = false;
  globalThis.fetch = async (url, options) => {
    const path = new URL(url).pathname;
    if (path === '/pair') return response(200, { token: 'b'.repeat(64) });
    if (path === '/poll') {
      pollCount += 1;
      if (pollCount === 1) {
        return response(200, { id: 'command-1', request: { action: 'tabs' } });
      }
      if (pollCount === 2) {
        await releaseSecondPoll.promise;
        return response(200, { id: 'command-2', request: { action: 'tabs' } });
      }
      return new Promise(() => {});
    }
    if (path === '/reply') {
      const body = JSON.parse(options.body);
      if (body.id === 'command-1') {
        firstReplySeen.resolve();
        return firstReplyResponse.promise;
      }
      if (body.id === 'command-2') {
        secondReplySeen = true;
        return response(200, {});
      }
      throw new Error(`Unexpected reply ${body.id}`);
    }
    if (path === '/disconnect') {
      disconnectCount += 1;
      return response(200, {});
    }
    throw new Error(`Unexpected ${path}`);
  };
  t.after(() => {
    firstReplyResponse.resolve(response(409, {}));
    releaseSecondPoll.resolve();
    disconnect();
    globalThis.fetch = originalFetch;
  });
  await connect({ code, tabId: 1, engine: 'chromium' });
  await firstReplySeen.promise;
  firstReplyResponse.resolve(response(409, { error: 'late reply' }));
  // Let post() reject and dispatch() handle the 409 before releasing the next
  // command. A broken implementation ends the session and never replies to it.
  await new Promise(resolve => setImmediate(resolve));
  releaseSecondPoll.resolve();
  await waitFor(() => secondReplySeen, 'session did not process a command after a late 409');
  assert.equal(disconnectCount, 0);
  assert.equal(status().phase, 'active');
});

test('invalid engine is rejected before any network request', async t => {
  const originalFetch = globalThis.fetch;
  let called = false;
  globalThis.fetch = async () => { called = true; return response(200, {}); };
  t.after(() => { globalThis.fetch = originalFetch; disconnect(); });
  await assert.rejects(connect({ code, tabId: 1, engine: 'netscape' }), /未知的浏览器类型/);
  assert.equal(called, false);
});
